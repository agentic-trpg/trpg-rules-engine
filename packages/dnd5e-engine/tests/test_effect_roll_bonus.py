"""Rule declarations, exact sources, and fixed ordinary-save evidence."""

import json

import pytest
from dnd5e_srd_data import MemoryAssetLoader

from dnd5e_engine.activities.effects import passive_effect_to_active_effect
from dnd5e_engine.evaluation import evaluate_bound_save
from dnd5e_engine.evaluation_contracts import SAVE_ROLL_BONUS_SCHEMA_VERSION, RuleEvaluationRequest
from dnd5e_engine.evaluation_effects import effect_state
from dnd5e_engine.evaluation_rng import RNGState
from dnd5e_engine.evaluation_roll_bonus import (
    RollBonusFact,
    effect_roll_bonus_entries,
    select_save_bonus_dice,
)
from dnd5e_engine.evaluation_ruleset import get_default_ruleset
from dnd5e_engine.evaluation_saves import save_roll_bonus_need
from dnd5e_engine.events import RollDieModifier
from tests.evaluation_support import HERO
from tests.test_stateless_spell_attack import spell_attack_wire


def application(spell, instance_id, *, caster="caster"):
    """Build the bound passive shape with a fixed, durable application identity."""
    return effect_state(
        passive_effect_to_active_effect(
            spell.passive_effects[0], target_id=HERO, caster_id=caster, concentration=True
        )
    ).model_copy(update={"effect_instance_id": instance_id})


def test_registration_compiles_one_instance_with_distinct_bound_rule_entries():
    loader = get_default_ruleset()
    spell = loader.get_spell("bless")
    passive = spell.passive_effects[0]
    canonical = application(spell, "canonical")
    (entry,) = effect_roll_bonus_entries(
        canonical, loader, holder_id=HERO, effect_instance_id="canonical"
    )
    assert entry.uses == ("attack", "save")
    assert (entry.source.effect_instance_id, entry.source.rule_entry_id) == (
        "canonical",
        passive.id,
    )

    changes = [
        change.model_copy(update={"value": "1d6"}) if change.key.endswith(".attack") else change
        for change in passive.changes
    ]
    adjusted = spell.model_copy(
        update={"passive_effects": [passive.model_copy(update={"changes": changes})]}
    )
    effective = MemoryAssetLoader(spells=[adjusted])
    exact = application(adjusted, "split")
    attack, save = effect_roll_bonus_entries(
        exact, effective, holder_id=HERO, effect_instance_id="split"
    )
    assert (attack.uses, attack.sides, attack.source.rule_entry_id) == (
        ("attack",),
        6,
        f"{passive.id}:attack",
    )
    assert (save.uses, save.sides, save.source.rule_entry_id) == (
        ("save",),
        4,
        f"{passive.id}:save",
    )
    assert attack.source.effect_instance_id == save.source.effect_instance_id == "split"
    with pytest.raises(ValueError, match="holder or instance"):
        effect_roll_bonus_entries(exact, effective, holder_id="other", effect_instance_id="split")
    with pytest.raises(ValueError, match="holder or instance"):
        effect_roll_bonus_entries(exact, effective, holder_id=HERO, effect_instance_id="other")
    with pytest.raises(ValueError, match="bound application"):
        effect_roll_bonus_entries(exact, loader, holder_id=HERO, effect_instance_id="split")
    with pytest.raises(ValueError, match="covered holder or use"):
        RollBonusFact(holder_id=HERO, use="save", entries=(save, save))


def test_fixed_context_selects_only_eligible_strongest_and_recency():
    loader = get_default_ruleset()
    bless, bane = (loader.get_spell(slug) for slug in ("bless", "bane"))
    effects = (
        application(bless, "first"),
        application(bane, "penalty"),
        application(bless, "latest"),
    )
    first, penalty, latest = (
        effect_roll_bonus_entries(
            effect, loader, holder_id=HERO, effect_instance_id=effect.effect_instance_id
        )[0]
        for effect in effects
    )
    conditional = first.model_copy(update={"strength": 10, "abilities": ("str",)})
    fact = RollBonusFact(holder_id=HERO, use="save", entries=(conditional, penalty, latest))
    assert [
        die.effect_source.effect_instance_id for die in select_save_bonus_dice(fact, "str")
    ] == ["first", "penalty"]
    assert [
        die.effect_source.effect_instance_id for die in select_save_bonus_dice(fact, "wis")
    ] == ["penalty", "latest"]
    equal = RollBonusFact(holder_id=HERO, use="save", entries=(first, penalty, latest))
    assert [
        die.effect_source.effect_instance_id for die in select_save_bonus_dice(equal, "str")
    ] == ["penalty", "latest"]


def test_winning_instance_keeps_its_multiple_applicable_rules():
    loader = get_default_ruleset()
    bless = loader.get_spell("bless")

    def entries(instance):
        effect = application(bless, instance)
        (standard,) = effect_roll_bonus_entries(
            effect, loader, holder_id=HERO, effect_instance_id=instance
        )
        second = standard.model_copy(
            update={
                "source": standard.source.model_copy(update={"rule_entry_id": "fixed-context"}),
                "abilities": ("wis",),
            }
        )
        return standard, second

    first, latest = entries("first"), entries("latest")
    fact = RollBonusFact(holder_id=HERO, use="save", entries=first + latest)
    assert tuple(die.effect_source for die in select_save_bonus_dice(fact, "wis")) == tuple(
        entry.source for entry in latest
    )
    assert tuple(die.effect_source for die in select_save_bonus_dice(fact, "str")) == (
        latest[0].source,
    )


def test_indexed_save_needs_coverage_before_rng_and_uses_exact_entry(monkeypatch):
    loader = get_default_ruleset()
    wire = spell_attack_wire("fire-bolt")
    wire["schema_version"] = SAVE_ROLL_BONUS_SCHEMA_VERSION
    snapshot = wire["state_snapshot"]
    snapshot.pop("combat_state")
    snapshot.update(
        snapshot_kind="non_combat",
        combat_setup=None,
        character_states=[snapshot["character_states"][0]],
    )
    wire.update(
        operation_kind="rules.save",
        payload={
            "kind": "rules.save",
            "target_id": HERO,
            "ability": "wis",
            "dc": 10,
            "advantage": [],
            "disadvantage": [],
            "is_magical": False,
        },
    )
    request = RuleEvaluationRequest.model_validate_json(json.dumps(wire))
    assert save_roll_bonus_need(request, loader) == (HERO, "save")
    with monkeypatch.context() as patch:
        patch.setattr(RNGState, "restore", lambda *_: pytest.fail("missing coverage drew RNG"))
        rejected = evaluate_bound_save(request, loader=loader)
    assert rejected.status == "unsupported"
    assert "save roll bonus fact is missing" in rejected.error.reason

    checked_empty = RollBonusFact(holder_id=HERO, use="save", entries=())
    empty = request.model_copy(update={"save_roll_bonus": checked_empty})
    assert save_roll_bonus_need(empty, loader) is None
    result = evaluate_bound_save(empty, loader=loader)
    assert result.status == "accepted", result.error
    assert not any(
        isinstance(die, RollDieModifier) for die in result.proposed_events[0].roll_detail.modifiers
    )

    bless = loader.get_spell("bless")
    exact = application(bless, "fixed-ward")
    entries = effect_roll_bonus_entries(
        exact, loader, holder_id=HERO, effect_instance_id="fixed-ward"
    )
    bound = empty.model_copy(
        update={
            "state_snapshot": empty.state_snapshot.model_copy(update={"effect_states": (exact,)}),
            "save_roll_bonus": RollBonusFact(holder_id=HERO, use="save", entries=entries),
        }
    )
    result = evaluate_bound_save(bound, loader=loader)
    assert result.status == "accepted", result.error
    (roll,) = result.proposed_events
    (die,) = (die for die in roll.roll_detail.modifiers if isinstance(die, RollDieModifier))
    rng = bound.rng_context.state.restore()
    assert roll.roll_detail.d20.faces == [rng.randint(1, 20)]
    assert (die.sides, die.face, die.effect_source) == (4, rng.randint(1, 4), entries[0].source)
    assert roll.roll_total == roll.natural + roll.modifier + die.value
    assert result.rng_transition.next_state == RNGState.capture(rng)
