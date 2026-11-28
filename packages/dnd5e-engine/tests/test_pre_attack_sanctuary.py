"""The pre-roll gate must be derived from a real bound applied spell."""

import json
import random
from dataclasses import replace

import pytest
from dnd5e_srd_data.loader import BundledAssetLoader, MemoryAssetLoader
from dnd5e_srd_data.schema.monster import MonsterTraitMechanic

from dnd5e_engine.activities.effects import passive_effect_to_active_effect
from dnd5e_engine.evaluation_actor import combatant
from dnd5e_engine.evaluation_contracts import CombatIntentPayload
from dnd5e_engine.evaluation_effects import EffectState, effect_state
from dnd5e_engine.evaluation_pre_attack import (
    MultipleSanctuaryApplicationsError,
    is_sanctuary_application,
    prepare_pre_attack,
    preview_pre_attack,
    resolve_pre_attack,
    sanctuary_application,
)
from dnd5e_engine.evaluation_preflight import EmptyAttackPlan, prepare_attack
from dnd5e_engine.evaluation_snapshot import capture_combat_snapshot
from dnd5e_engine.evaluation_state import CombatSnapshot, InventoryState
from dnd5e_engine.specs import GridScene
from tests.evaluation_support import FOE, HERO, WEAPON, synthetic_combat, synthetic_loader
from tests.test_stateless_attack import execute
from tests.test_stateless_haste import apply_haste, haste_case


def _case():
    """Make one admitted attack with a bound canonical Sanctuary application."""
    _, live = synthetic_combat()
    snapshot = capture_combat_snapshot(
        live,
        resource_state=None,
        casting_state=None,
        inventory_state=InventoryState(entries=()),
        grid=GridScene(width=3, height=3),
        world_version=7,
        combat_id="combat:sanctuary",
    )
    bundled = BundledAssetLoader()
    loader = MemoryAssetLoader(
        items=[synthetic_loader().get_weapon(WEAPON)],
        spells=[bundled.get_spell("sanctuary")],
    )
    caster = combatant(next(actor for actor in snapshot.character_states if actor.entity_id == FOE))
    ward = sanctuary_application(caster, FOE, "wis", loader)
    snapshot = CombatSnapshot.model_validate_json(
        snapshot.model_copy(update={"effect_states": (ward,)}).model_dump_json()
    )
    actor = next(actor for actor in snapshot.character_states if actor.entity_id == HERO)
    assert actor.is_alive
    intent = CombatIntentPayload(intent_type="attack", weapon_id=WEAPON, target_id=FOE)
    # The existing attack preflight has its own effect-profile admission; this
    # stage exercises the gate against an otherwise admitted ordinary plan.
    plain = snapshot.model_copy(update={"effect_states": ()})
    admission = prepare_attack(plain, HERO, intent, loader)
    assert admission.status == "accepted", admission.error
    return snapshot, admission.plan, loader, ward


def test_sanctuary_gate_uses_applied_cast_dc_and_draws_only_on_resolution():
    """The ward stores a sourced DC; Query is pure and a save retains dice."""
    snapshot, plan, loader, ward = _case()
    assert is_sanctuary_application(ward, loader)
    gate = prepare_pre_attack(snapshot, plan, loader)
    assert gate is not None
    assert gate.effect_origin == ward.origin
    assert gate.dc == ward.flags["sanctuary_save_dc"]
    rng = random.Random(17)
    before = rng.getstate()
    assert preview_pre_attack(gate) == ("sanctuary", "wis")
    assert rng.getstate() == before
    outcome = resolve_pre_attack(gate, rng)
    assert rng.getstate() != before
    assert outcome.save.dc == gate.dc
    assert outcome.save.natural is not None
    assert outcome.save.roll_detail is not None
    assert outcome.decision == ("continue_attack" if outcome.save.succeeded else "choose_or_lose")


def test_sanctuary_uses_original_cast_dc_after_caster_changes():
    """The saved application, not current caster ability, sets the gate DC."""
    snapshot, plan, loader, ward = _case()
    original_dc = ward.flags["sanctuary_save_dc"]
    changed = snapshot.model_copy(
        update={
            "character_states": tuple(
                actor.model_copy(update={"wisdom": 20}) if actor.entity_id == FOE else actor
                for actor in snapshot.character_states
            )
        }
    )
    assert prepare_pre_attack(changed, plan, loader).dc == original_dc


@pytest.mark.parametrize("resistant", [False, True])
def test_sanctuary_save_marks_magical_effect_for_actual_magic_resistance(resistant):
    """The existing save path applies a typed magic trait only when present."""
    snapshot, plan, _, ward = _case()
    bundled = BundledAssetLoader()
    loader = MemoryAssetLoader(
        items=[synthetic_loader().get_weapon(WEAPON)],
        spells=[bundled.get_spell("sanctuary")],
        traits=[bundled.get_trait("magic-resistance")],
    )
    if resistant:
        saver = next(actor for actor in snapshot.character_states if actor.entity_id == HERO)
        saver = saver.model_copy(
            update={
                "entity_type": "NPC",
                "trait_mechanics": [MonsterTraitMechanic.MAGIC_RESISTANCE],
            }
        )
        snapshot = snapshot.model_copy(
            update={
                "character_states": tuple(
                    saver if actor.entity_id == HERO else actor
                    for actor in snapshot.character_states
                )
            }
        )
        plan = replace(plan, actor=combatant(saver))
    gate = prepare_pre_attack(snapshot, plan, loader)
    assert gate is not None
    assert gate.effect_origin == ward.origin
    outcome = resolve_pre_attack(gate, random.Random(0))
    assert outcome.save.advantage == ("advantage" if resistant else "normal")
    assert len(outcome.save.roll_detail.d20.faces) == (2 if resistant else 1)
    assert outcome.save.dc == ward.flags["sanctuary_save_dc"]


@pytest.mark.parametrize("succeeded", [False, True])
def test_fixed_save_result_preserves_gate_context_and_candidate_rng(monkeypatch, succeeded):
    """A fixed downstream save result keeps source, decision and RNG handoff."""
    import dnd5e_engine.evaluation_pre_attack as pre_attack

    snapshot, plan, loader, ward = _case()
    gate = prepare_pre_attack(snapshot, plan, loader)
    assert gate is not None
    actual_resolve = pre_attack.resolve_snapshot_save
    seen = []

    def fixed_save(actor, payload, rng, **kwargs):
        seen.append((actor.entity_id, payload, kwargs))
        rolled = actual_resolve(actor, payload, rng, **kwargs)
        return rolled.model_copy(update={"succeeded": succeeded})

    monkeypatch.setattr(pre_attack, "resolve_snapshot_save", fixed_save)
    rng = random.Random(17)
    outcome = resolve_pre_attack(gate, rng)
    reference = random.Random(17)
    actual_resolve(gate.save_actor, seen[0][1], reference)
    assert rng.getstate() == reference.getstate()
    assert seen[0][0] == HERO
    assert seen[0][1].target_id == HERO
    assert seen[0][1].ability == "wis"
    assert seen[0][1].dc == ward.flags["sanctuary_save_dc"]
    assert seen[0][1].is_magical is True
    assert seen[0][1].source_id == ward.origin
    assert outcome.gate.effect_origin == ward.origin
    assert outcome.save.roll_detail is not None
    assert outcome.decision == ("continue_attack" if succeeded else "choose_or_lose")


def test_sanctuary_rejects_unbound_or_tampered_application():
    """A matching name with a forged or absent captured DC cannot trigger."""
    snapshot, plan, loader, ward = _case()
    for flags in ({}, {"sanctuary_save_dc": 99, "other": True}):
        bad = ward.model_copy(update={"flags": flags})
        changed = snapshot.model_copy(update={"effect_states": (bad,)})
        with pytest.raises(ValueError, match="valid applied bound effect"):
            prepare_pre_attack(changed, plan, loader)
    disabled = ward.model_copy(update={"disabled": True})
    assert (
        prepare_pre_attack(snapshot.model_copy(update={"effect_states": (disabled,)}), plan, loader)
        is None
    )


@pytest.mark.parametrize("spell_id,sign", [("bless", 1), ("bane", -1)])
def test_sanctuary_nested_save_uses_current_canonical_bonus_die(spell_id, sign):
    """A current applied save modifier reaches the nested save with provenance."""
    snapshot, plan, _, ward = _case()
    bundled = BundledAssetLoader()
    spell = bundled.get_spell(spell_id)
    loader = MemoryAssetLoader(
        items=[synthetic_loader().get_weapon(WEAPON)],
        spells=[bundled.get_spell("sanctuary"), spell],
    )
    bonus = effect_state(
        passive_effect_to_active_effect(
            spell.passive_effects[0],
            target_id=HERO,
            caster_id="caster:blessing",
            concentration=True,
        )
    )
    current = snapshot.model_copy(update={"effect_states": (ward, bonus)})
    gate = prepare_pre_attack(current, plan, loader)
    assert gate is not None
    assert [(die.source, die.sides, die.sign) for die in gate.bonus_dice] == [
        (f"{bonus.id}@{bonus.origin}", 4, sign)
    ]
    outcome = resolve_pre_attack(gate, random.Random(3))
    assert outcome.save.roll_detail is not None
    assert any(
        modifier.source == f"{bonus.id}@{bonus.origin}"
        for modifier in outcome.save.roll_detail.modifiers
    )


def test_unknown_save_effect_fails_before_rng():
    """An unreviewed effect on the saving actor cannot be treated as no effect."""
    snapshot, plan, loader, ward = _case()
    unknown = ward.model_copy(update={"target_id": HERO, "id": "effect:unreviewed"})
    current = snapshot.model_copy(update={"effect_states": (ward, unknown)})
    with pytest.raises(ValueError, match="unsupported save effect"):
        prepare_pre_attack(current, plan, loader)


def test_cast_longstrider_on_saver_is_validated_but_adds_no_wisdom_die():
    """A world movement effect cannot be mistaken for a nested save die."""
    from tests.test_stateless_attack_active_effects import _world_effect_wire

    snapshot, plan, _, ward = _case()
    _, produced, world_loader = _world_effect_wire(HERO)
    effect = EffectState.model_validate_json(json.dumps(produced))
    loader = MemoryAssetLoader(
        items=[synthetic_loader().get_weapon(WEAPON)],
        spells=[world_loader.get_spell("longstrider"), BundledAssetLoader().get_spell("sanctuary")],
    )
    current = snapshot.model_copy(update={"effect_states": (ward, effect)})
    gate = prepare_pre_attack(current, plan, loader)
    assert gate is not None
    assert gate.bonus_dice == ()
    malformed = effect.model_copy(update={"changes": ()})
    with pytest.raises(ValueError, match="unsupported save effect"):
        prepare_pre_attack(
            current.model_copy(update={"effect_states": (ward, malformed)}), plan, loader
        )


def test_overlapping_sanctuary_reports_every_instance_before_save_or_rng():
    """Conflicting active applications cannot select an arbitrary cast DC."""
    snapshot, plan, loader, original = _case()
    low_caster = plan.target.model_copy(update={"entity_id": "caster:low", "wisdom": 10})
    high_caster = plan.target.model_copy(update={"entity_id": "caster:high", "wisdom": 18})
    low = sanctuary_application(low_caster, FOE, "wis", loader).model_copy(
        update={"effect_instance_id": "ward:low"}
    )
    high = sanctuary_application(high_caster, FOE, "wis", loader).model_copy(
        update={"effect_instance_id": "ward:high"}
    )
    assert low.flags["sanctuary_save_dc"] < high.flags["sanctuary_save_dc"]
    for order in ((low, high), (high, low)):
        with pytest.raises(MultipleSanctuaryApplicationsError) as caught:
            prepare_pre_attack(snapshot.model_copy(update={"effect_states": order}), plan, loader)
        assert [item[0] for item in caught.value.effect_instances] == [
            item.effect_instance_id for item in order
        ]
        assert all(item.origin not in str(caught.value) for item in order)
        assert all(item.target_id not in str(caught.value) for item in order)
        assert all(item.effect_instance_id not in str(caught.value) for item in order)
    later_equal = sanctuary_application(
        high_caster.model_copy(update={"entity_id": "caster:later"}), FOE, "wis", loader
    ).model_copy(update={"effect_instance_id": "ward:later"})
    with pytest.raises(MultipleSanctuaryApplicationsError) as caught:
        prepare_pre_attack(
            snapshot.model_copy(update={"effect_states": (high, later_equal)}), plan, loader
        )
    assert [item[0] for item in caught.value.effect_instances] == ["ward:high", "ward:later"]
    assert (
        prepare_pre_attack(snapshot.model_copy(update={"effect_states": ()}), plan, loader) is None
    )
    malformed = original.model_copy(update={"flags": {}})
    with pytest.raises(ValueError, match="valid applied bound effects"):
        prepare_pre_attack(
            snapshot.model_copy(update={"effect_states": (low, malformed, high)}),
            plan,
            loader,
        )
    assert (
        prepare_pre_attack(
            snapshot.model_copy(
                update={"effect_states": (low, high.model_copy(update={"disabled": True}))}
            ),
            plan,
            loader,
        ).effect_instance_id
        == "ward:low"
    )


def test_empty_aim_does_not_consult_sanctuary_on_other_creatures():
    """An admitted empty aim has no creature that can be protected."""
    snapshot, plan, loader, ward = _case()
    empty = EmptyAttackPlan(
        actor=plan.actor,
        weapon=plan.weapon,
        activity=plan.activity,
        target_cell="2,2",
        distance_ft=10,
        range_bands_ft=plan.range_bands_ft,
        participants=plan.participants,
        action_grant=plan.action_grant,
    )
    assert (
        prepare_pre_attack(snapshot.model_copy(update={"effect_states": (ward,)}), empty, loader)
        is None
    )


def test_actual_haste_on_saver_is_neutral_to_sanctuary_wisdom_save():
    """A public Haste cast supplies a verified graph without a Wisdom modifier."""
    request, haste_loader = haste_case(target=HERO)
    cast_result = execute(request, haste_loader)
    assert cast_result.status == "accepted", cast_result.error
    hasted = apply_haste(request.state_snapshot, cast_result)
    canonical = BundledAssetLoader()
    loader = MemoryAssetLoader(
        items=[haste_loader.get_item(s) for s in haste_loader.list_slugs("items")],
        spells=[haste_loader.get_spell(s) for s in haste_loader.list_slugs("spells")]
        + [canonical.get_spell("sanctuary"), canonical.get_spell("bless")],
        classes=[haste_loader.get_class(s) for s in haste_loader.list_slugs("classes")],
        subclasses=[haste_loader.get_subclass(s) for s in haste_loader.list_slugs("subclasses")],
        features=[haste_loader.get_feature(s) for s in haste_loader.list_slugs("features")],
        conditions=[haste_loader.get_condition(s) for s in haste_loader.list_slugs("conditions")],
    )
    caster = combatant(next(a for a in hasted.character_states if a.entity_id == FOE))
    ward = sanctuary_application(caster, FOE, "wis", loader)
    combined = hasted.model_copy(update={"effect_states": (*hasted.effect_states, ward)})
    _, plan, _, _ = _case()
    gate = prepare_pre_attack(combined, plan, loader)
    assert gate is not None
    assert gate.bonus_dice == ()
    assert gate.advantage == ()
    bless = effect_state(
        passive_effect_to_active_effect(
            canonical.get_spell("bless").passive_effects[0],
            target_id=HERO,
            caster_id="caster:bless",
            concentration=True,
        )
    )
    with_bless = combined.model_copy(update={"effect_states": (*hasted.effect_states, bless, ward)})
    blessed_gate = prepare_pre_attack(with_bless, plan, loader)
    assert blessed_gate is not None
    assert [(die.source, die.sign) for die in blessed_gate.bonus_dice] == [
        (f"{bless.id}@{bless.origin}", 1)
    ]
    haste = next(effect for effect in hasted.effect_states if effect.id == "effect:hasted")
    corrupted = haste.model_copy(update={"flags": {"unreviewed": True}})
    altered = combined.model_copy(update={"effect_states": (corrupted, ward)})
    with pytest.raises(ValueError, match="elapsed-time passive spell effect"):
        prepare_pre_attack(altered, plan, loader)
