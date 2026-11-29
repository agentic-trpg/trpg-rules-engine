"""Actual attacks against an authorized Hold Person caster, including mixed packets."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from random import Random

import pytest
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader
from dnd5e_srd_data.schema.common import DamagePart

from dnd5e_engine import evaluation_concentration as concentration
from dnd5e_engine import orchestrator as orch
from dnd5e_engine.evaluation_casting import ActorCastingState, CastingState, ClassSpellSource
from dnd5e_engine.evaluation_contracts import CombatIntentPayload, RuleEvaluationRequest
from dnd5e_engine.evaluation_resources import FeatureResource, ResourceState, SlotResource
from dnd5e_engine.evaluation_rng import RNGState
from dnd5e_engine.evaluation_ruleset import ruleset_binding
from dnd5e_engine.evaluation_snapshot import capture_combat_snapshot
from dnd5e_engine.events import ConcentrationCheck, DamageApplied
from dnd5e_engine.specs import GridScene
from tests.evaluation_support import FOE, HERO, WEAPON, synthetic_loader
from tests.test_stateless_attack import execute, next_request, pass_after_attack
from tests.test_stateless_concentration import apply_candidate, concentration_case
from tests.test_stateless_item_closure_core import isolate
from tests.test_stateless_reactions import KNOWN
from tests.turn_event_oracle import with_round_ends

ATTACKER = "char:attacker"


def attack_concentration_case(
    *, seed=0, mixed=False, hp=40, temp=0, immune=False, resist=False, pc=False
):
    candidate, handle, live, _ = concentration_case(npc=True, seed=seed, hp=hp, temp=temp)
    canonical = BundledAssetLoader()
    grants = {
        g.slug
        for definition in (canonical.get_class("wizard"), canonical.get_subclass("evoker"))
        for g in definition.granted_features
        if g.ref_type == "feature" and g.level <= 5
    }
    weapon = (
        synthetic_loader()
        .get_weapon(WEAPON)
        .model_copy(
            update={
                "damage_parts": [DamagePart(dice="12", damage_type="slashing")]
                + ([DamagePart(dice="12", damage_type="fire")] if mixed else []),
            }
        )
    )
    known = tuple("hold-person" if slug == "mirror-image" else slug for slug in KNOWN)
    loader = MemoryAssetLoader(
        items=[weapon],
        spells=[canonical.get_spell(s) for s in known],
        classes=[canonical.get_class("wizard")],
        subclasses=[canonical.get_subclass("evoker")],
        features=[canonical.get_feature(s) for s in sorted(grants)],
        conditions=[canonical.get_condition("paralyzed")],
    )
    held, caster = live.initiative
    attacker = held.model_copy(
        update={
            "entity_id": ATTACKER,
            "name": "Attacker",
            "conditions": [],
            "movement_remaining": 30,
            "initiative": 25,
            "strength": 10,
        }
    )
    caster = caster.model_copy(
        update={
            "class_slug": "wizard",
            "classes": {"wizard": 5},
            "character_level": 5,
            "subclass_slug": "evoker",
            "granted_features": tuple(sorted(grants)),
            "intelligence": 18,
            "spellcasting_ability": "int",
            "proficiency_bonus_override": None,
            "save_proficiencies": ["int", "wis"],
            "ac": 1,
            "damage_resistances": ["slashing"] if resist else [],
            "damage_immunities": ["slashing", "fire"] if immune else [],
        }
    )
    live.initiative = [attacker, held, caster]
    live.current_actor_id = ATTACKER
    live.party_ids.add(ATTACKER)
    if pc:
        live.initiative = [
            actor.model_copy(
                update={"entity_type": "Character" if actor.entity_id == FOE else "NPC"}
            )
            for actor in live.initiative
        ]
        live.party_ids = {FOE}
        live.encounter_ids = {ATTACKER, HERO}
        live.xp_value_by_entity = {ATTACKER: 0, HERO: 0}
    live.actor_zone.update({ATTACKER: "0,0", HERO: "0,1"})
    live.movement_ledgers[ATTACKER] = deepcopy(live.movement_ledgers[HERO])
    live.tracked_hp[ATTACKER] = attacker.hp_current
    live.ruleset_loader = loader
    live.spell_slots_by_entity = {ATTACKER: {}, HERO: {}, FOE: {1: 4, 2: 2, 3: 2}}
    live.pact_slots_by_entity = {a.entity_id: {} for a in live.initiative}
    live.custom_counters_by_entity = {
        ATTACKER: {},
        HERO: {},
        FOE: {"feature_use:arcane-recovery": {"spent": 0}},
    }
    live.spells_known_by_entity = {ATTACKER: [], HERO: [], FOE: list(known)}
    resources = ResourceState(
        pools=(
            *(
                SlotResource(
                    kind="spell_slot",
                    owner_id=FOE,
                    pool_id=f"spell:{level}",
                    level=level,
                    current=current,
                    maximum=maximum,
                )
                for level, current, maximum in ((1, 4, 4), (2, 2, 3), (3, 2, 2))
            ),
            FeatureResource(
                kind="feature_uses",
                owner_id=FOE,
                pool_id="arcane-recovery",
                feature_slug="arcane-recovery",
                current=1,
                maximum=1,
            ),
        )
    )
    casting = CastingState(
        actors=(
            ActorCastingState(
                actor_id=FOE,
                verbal_available=True,
                materials=(),
                sources=(
                    ClassSpellSource(
                        source_id="class:wizard",
                        class_slug="wizard",
                        ability="int",
                        known_spells=known,
                        prepared_spells=known[-9:],
                    ),
                ),
            ),
        )
    )
    snapshot = capture_combat_snapshot(
        live,
        grid=GridScene(width=3, height=3),
        world_version=7,
        combat_id=candidate.state_snapshot.combat_state.combat_id,
        inventory_state=candidate.state_snapshot.inventory_state,
        resource_state=resources,
        casting_state=casting,
    )
    request = RuleEvaluationRequest(
        schema_version=candidate.schema_version,
        session_id=candidate.session_id,
        command_id="attack:concentration",
        operation_kind="combat.intent",
        actor_id=ATTACKER,
        payload=CombatIntentPayload(intent_type="attack", weapon_id=WEAPON, target_id=FOE),
        state_snapshot=snapshot,
        ruleset_binding=ruleset_binding(loader),
        rng_context=candidate.rng_context,
    )
    return request, handle, live, loader


def test_legacy_one_concentration_check_per_completed_mixed_damage_instance():
    request, handle, live, _ = attack_concentration_case(mixed=True, temp=200)
    asyncio.run(orch.submit_player_intent(handle, ATTACKER, request.payload))
    checks = [e for e in live.event_log if isinstance(e, ConcentrationCheck)]
    assert len(checks) == 1
    assert checks[0].dc == 12
    assert checks[0].natural == 14


@pytest.mark.parametrize("seed,success", [(0, True), (5, False), (31, None)])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("pc", [False, True])
def test_actual_attack_full_state_event_rng_parity(seed, success, mixed, pc, monkeypatch):
    request, handle, live, loader = attack_concentration_case(seed=seed, mixed=mixed, pc=pc)
    original = deepcopy(request)
    asyncio.run(orch.submit_player_intent(handle, ATTACKER, request.payload))
    attack_events = tuple(live.event_log)
    with monkeypatch.context() as scoped:
        isolate(scoped)
        result = execute(request, loader)
        assert result.status == "accepted", result.error
        assert execute(request, loader) == result
    attacked = apply_candidate(request.state_snapshot, result)
    assert result.proposed_events == attack_events[: len(result.proposed_events)]
    assert attacked.combat_state.current_turn_index == 0
    assert attacked.combat_state.turn_serial == original.state_snapshot.combat_state.turn_serial
    assert attacked.resource_state == original.state_snapshot.resource_state
    passed, events = pass_after_attack(request, result, attacked, loader)
    after = apply_candidate(attacked, passed)
    auto_handoff = success is None or not mixed or success
    assert events[: len(attack_events)] == attack_events
    extra = events[len(attack_events) :]
    assert [e.type for e in extra] == (
        ["turn_phase", "save_rolled"]
        + (["effect_expired", "condition_removed"] if success is None else [])
        + ["turn_ended", "turn_started", "turn_phase"]
        if auto_handoff
        else []
    )
    if auto_handoff:
        assert extra[0].actor_id == HERO
        assert extra[0].phase == "turn_end"
        assert extra[1].target_id == HERO
        assert extra[-2].actor_id == FOE
        assert extra[-1].actor_id == FOE
        assert extra[-1].phase == "turn_start"
    assert after.combat_state.current_turn_index == (2 if auto_handoff else 1)
    assert after.combat_state.turn_serial == attacked.combat_state.turn_serial + (
        2 if auto_handoff else 1
    )
    assert after.combat_state.last_ended_turn == (
        attacked.combat_state.round_number,
        HERO if auto_handoff else ATTACKER,
    )
    if auto_handoff:
        save = [e for e in passed.proposed_events if e.type == "save_rolled"]
        assert len(save) == 1
        rng = result.rng_transition.next_state.restore()
        assert save[0].natural == rng.randint(1, 20)
        assert passed.rng_transition.next_state == RNGState.capture(rng)
    else:
        assert not any(e.type == "save_rolled" for e in passed.proposed_events)
        assert passed.rng_transition.next_state == result.rng_transition.next_state
    legacy = capture_combat_snapshot(
        live,
        grid=GridScene(width=3, height=3),
        world_version=7,
        combat_id=after.combat_state.combat_id,
        inventory_state=after.inventory_state,
        resource_state=after.resource_state,
        casting_state=after.casting_state,
    )
    actual_state = after.model_dump(mode="python")
    legacy_state = legacy.model_dump(mode="python")
    for state in (actual_state, legacy_state):
        for field in ("current_turn_index", "last_ended_turn", "turn_serial"):
            state["combat_state"].pop(field)
        if auto_handoff:
            state["combat_state"].pop("effect_lifecycles")
        if success is None:
            for field in (
                "concentration_chain",
                "concentration_rounds_remaining",
                "conditions_by_effect",
            ):
                state["combat_state"].pop(field)
            state.pop("effect_states")
            for actor in state["character_states"]:
                if actor["entity_id"] == HERO:
                    actor.pop("conditions")
                    actor.pop("movement_remaining")
                elif actor["entity_id"] == FOE:
                    actor.pop("concentration_effect_id")
    if success is None:
        assert not after.effect_states
        assert not after.combat_state.effect_lifecycles
        assert not after.combat_state.conditions_by_effect
        assert FOE not in after.combat_state.concentration_chain
        assert not next(a for a in after.character_states if a.entity_id == HERO).conditions
    elif auto_handoff:
        assert after.effect_states == attacked.effect_states
        assert after.combat_state.conditions_by_effect == attacked.combat_state.conditions_by_effect
        old_clock = attacked.combat_state.effect_lifecycles[0]
        assert len(attacked.combat_state.effect_lifecycles) == 1
        assert len(after.combat_state.effect_lifecycles) == 1
        new_clock = after.combat_state.effect_lifecycles[0]
        assert new_clock == old_clock.model_copy(
            update={
                "state": replace(
                    old_clock.state,
                    last_repeat_turn_serial=after.combat_state.turn_serial - 1,
                )
            }
        )
    if auto_handoff:
        assert after.character_states[2].action_available
    assert not after.character_states[0].action_available
    assert actual_state == legacy_state
    checks = [e for e in result.proposed_events if isinstance(e, ConcentrationCheck)]
    assert len(checks) == (0 if success is None else 1)
    if success is not None:
        # With one 12-damage packet DC=10: seed 5's 9+2 save succeeds.
        assert checks[0].succeeded is (success if mixed else True)
        # The NPC weapon path carries its explicit +3 damage bonus.
        damage = (24 if mixed else 12) + (3 if pc else 0)
        assert checks[0].dc == (damage // 2 if mixed else 10)
        assert after.character_states[-1].hp_current == 40 - damage
    assert after.resource_state == original.state_snapshot.resource_state
    assert request == original


@pytest.mark.parametrize(
    "immune,resist,total,dc",
    [(False, False, 24, 12), (False, True, 18, 10), (True, False, 0, None)],
)
def test_post_defense_aggregate_includes_temporary_hp(immune, resist, total, dc, monkeypatch):
    request, _, _, loader = attack_concentration_case(
        mixed=True, temp=200, immune=immune, resist=resist
    )
    isolate(monkeypatch)
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    after = apply_candidate(request.state_snapshot, result)
    assert (after.character_states[-1].hp_current, after.character_states[-1].temp_hp) == (
        40,
        200 - total,
    )
    checks = [e for e in result.proposed_events if isinstance(e, ConcentrationCheck)]
    assert [e.dc for e in checks] == ([] if dc is None else [dc])
    assert sum(e.amount for e in result.proposed_events if isinstance(e, DamageApplied)) == total
    rng = Random(0)
    rng.randint(1, 20)
    if dc is not None:
        rng.randint(1, 20)
    assert result.rng_transition.next_state == RNGState.capture(rng)


@pytest.mark.parametrize("pc", [False, True])
def test_atomic_cleanup_on_lethal_attack_and_version_fence(pc, monkeypatch):
    request, handle, live, loader = attack_concentration_case(mixed=True, hp=1, pc=pc)
    asyncio.run(orch.submit_player_intent(handle, ATTACKER, request.payload))
    isolate(monkeypatch)
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    after = apply_candidate(request.state_snapshot, result)
    assert (FOE in after.combat_state.dead_ids) is (not pc)
    assert after.character_states[-1].hp_current == 0
    assert after.character_states[-1].is_alive is pc
    assert not after.effect_states
    assert not after.combat_state.concentration_chain
    assert not after.combat_state.conditions_by_effect
    assert not after.combat_state.effect_lifecycles
    assert not next(a for a in after.character_states if a.entity_id == HERO).conditions
    passed, events = pass_after_attack(request, result, after, loader)
    assert tuple(live.event_log)[: len(events)] == events
    if not pc:
        assert not any(e.type == "turn_started" for e in passed.proposed_events)
        assert [e.type for e in passed.proposed_events][-1:] == ["turn_ended"]
    else:
        assert any(e.type == "turn_started" for e in passed.proposed_events)
    assert passed.rng_transition.next_state == RNGState.capture(live.rng)
    with pytest.raises(AssertionError):
        apply_candidate(request.state_snapshot, result, world_version=8)
    with pytest.raises(AssertionError):
        apply_candidate(after, result)


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
def test_fault_after_real_concentration_roll_returns_no_partial_candidate(failure, monkeypatch):
    request, _, _, loader = attack_concentration_case(mixed=True)
    before = deepcopy(request)
    original = concentration.roll_snapshot_save
    seen = []

    def broken(*args, **kwargs):
        seen.append(original(*args, **kwargs))
        raise failure("after concentration roll")

    isolate(monkeypatch)
    monkeypatch.setattr(concentration, "roll_snapshot_save", broken)
    with pytest.raises(failure, match="after concentration roll"):
        execute(request, loader)
    assert len(seen) == 1
    assert request == before


@pytest.mark.parametrize(
    "corruption", ["source", "lineage", "clock", "feature", "dead_caster", "mastery", "style"]
)
def test_incomplete_mechanical_closure_fails_before_rng(corruption, monkeypatch):
    request, _, _, loader = attack_concentration_case()
    snapshot = request.state_snapshot
    if corruption == "source":
        effect = snapshot.effect_states[0]
        snapshot = snapshot.model_copy(
            update={
                "effect_states": (
                    effect.model_copy(
                        update={
                            "lifecycle": effect.lifecycle.model_copy(
                                update={"source_id": "missing"}
                            )
                        }
                    ),
                )
            }
        )
    elif corruption in {"lineage", "clock"}:
        field = "conditions_by_effect" if corruption == "lineage" else "effect_lifecycles"
        snapshot = snapshot.model_copy(
            update={"combat_state": snapshot.combat_state.model_copy(update={field: ()})}
        )
    elif corruption in {"mastery", "style"}:
        actors = snapshot.character_states
        field = "weapon_mastery_slugs" if corruption == "mastery" else "fighting_styles"
        snapshot = snapshot.model_copy(
            update={
                "character_states": (
                    actors[0].model_copy(
                        update={field: (WEAPON if field == "weapon_mastery_slugs" else "archery",)}
                    ),
                    *actors[1:],
                )
            }
        )
    else:
        actors = snapshot.character_states
        value = {"granted_features": (*actors[-1].granted_features, "unknown-save-hook")}
        if corruption == "dead_caster":
            value = {"is_alive": False, "hp_current": 0}
        snapshot = snapshot.model_copy(
            update={"character_states": (*actors[:-1], actors[-1].model_copy(update=value))}
        )
    request = request.model_copy(update={"state_snapshot": snapshot})
    isolate(monkeypatch)
    monkeypatch.setattr(
        RNGState, "restore", lambda *a: pytest.fail("unsupported path restored RNG")
    )
    result = execute(request, loader)
    assert result.status == "unsupported"
    assert result.state_delta is result.rng_transition is None
    assert result.proposed_events == ()


def test_multitarget_lineage_cleanup_and_concurrent_replay(monkeypatch):
    from dnd5e_engine.events import EffectApplied
    from dnd5e_engine.lib_loader import scoped_lib_loader

    request, handle, live, loader = attack_concentration_case(seed=5, mixed=True)
    held = live.initiative[1].model_copy(update={"entity_id": "char:held-two", "conditions": []})
    live.initiative.append(held)
    live.party_ids.add(held.entity_id)
    live.actor_zone[held.entity_id] = "2,2"
    live.movement_ledgers[held.entity_id] = deepcopy(live.movement_ledgers[HERO])
    live.tracked_hp[held.entity_id] = held.hp_current
    for values, empty in (
        (live.spell_slots_by_entity, {}),
        (live.pact_slots_by_entity, {}),
        (live.spells_known_by_entity, []),
        (live.custom_counters_by_entity, {}),
    ):
        values[held.entity_id] = empty
    effect = live.active_effects[HERO][0].model_copy(update={"target_id": held.entity_id})
    with scoped_lib_loader(loader):
        orch._emit(live, EffectApplied(effect=effect))
    live.concentration_chain[FOE].append((held.entity_id, effect.id, effect.origin))
    live.event_log.clear()
    snapshot = capture_combat_snapshot(
        live,
        grid=GridScene(width=3, height=3),
        world_version=7,
        combat_id=request.state_snapshot.combat_state.combat_id,
        inventory_state=request.state_snapshot.inventory_state,
        resource_state=request.state_snapshot.resource_state,
        casting_state=request.state_snapshot.casting_state,
    )
    request = request.model_copy(update={"state_snapshot": snapshot})
    before = deepcopy(request)
    asyncio.run(orch.submit_player_intent(handle, ATTACKER, request.payload))
    with monkeypatch.context() as scoped:
        isolate(scoped)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: execute(request, loader), range(4)))
    assert all(result == results[0] for result in results)
    result = results[0]
    assert result.status == "accepted", result.error
    after = apply_candidate(snapshot, result)
    assert not after.effect_states
    assert all(not a.conditions for a in after.character_states)
    passed, events = pass_after_attack(request, result, after, loader)
    assert events == tuple(live.event_log)
    assert passed.rng_transition.next_state == RNGState.capture(live.rng)
    assert request == before


def test_pass_after_attack_wraps_round_and_preserves_concentration_clock(monkeypatch):
    request, handle, live, loader = attack_concentration_case(mixed=True)
    attacker, held, caster = live.initiative
    live.initiative = [held, caster, attacker]
    live.current_turn_index = 2
    snapshot = capture_combat_snapshot(
        live,
        grid=GridScene(width=3, height=3),
        world_version=7,
        combat_id=request.state_snapshot.combat_state.combat_id,
        inventory_state=request.state_snapshot.inventory_state,
        resource_state=request.state_snapshot.resource_state,
        casting_state=request.state_snapshot.casting_state,
    )
    request = request.model_copy(update={"state_snapshot": snapshot})
    asyncio.run(orch.submit_player_intent(handle, ATTACKER, request.payload))
    isolate(monkeypatch)
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    attacked = apply_candidate(snapshot, result)
    assert attacked.combat_state.round_number == snapshot.combat_state.round_number
    passed, events = pass_after_attack(request, result, attacked, loader)
    after = apply_candidate(attacked, passed)
    assert after.combat_state.round_number == snapshot.combat_state.round_number + 1
    assert (
        after.combat_state.concentration_rounds_remaining
        == snapshot.combat_state.concentration_rounds_remaining
    )
    legacy = capture_combat_snapshot(
        live,
        grid=GridScene(width=3, height=3),
        world_version=7,
        combat_id=snapshot.combat_state.combat_id,
        inventory_state=after.inventory_state,
        resource_state=after.resource_state,
        casting_state=after.casting_state,
    )
    assert after.character_states == legacy.character_states
    assert after.effect_states == legacy.effect_states
    assert after.combat_state.concentration_chain == legacy.combat_state.concentration_chain
    assert [e.type for e in passed.proposed_events].count("round_ended") == 1
    assert [e.type for e in passed.proposed_events][-5:] == [
        "turn_phase",
        "save_rolled",
        "turn_ended",
        "turn_started",
        "turn_phase",
    ]
    expected_legacy_events = with_round_ends(live.event_log)
    assert events[: len(expected_legacy_events)] == expected_legacy_events
    save = [e for e in passed.proposed_events if e.type == "save_rolled"]
    assert len(save) == 1
    rng = result.rng_transition.next_state.restore()
    assert save[0].natural == rng.randint(1, 20)
    assert passed.rng_transition.next_state == RNGState.capture(rng)


def test_self_damage_source_turn_hooks_refuse_before_rng(monkeypatch):
    request, _, _, loader = attack_concentration_case()
    snapshot = request.state_snapshot.model_copy(
        update={
            "combat_state": request.state_snapshot.combat_state.model_copy(
                update={"current_turn_index": 2}
            )
        }
    )
    request = request.model_copy(update={"actor_id": FOE, "state_snapshot": snapshot})
    isolate(monkeypatch)
    monkeypatch.setattr(RNGState, "restore", lambda *a: pytest.fail("refusal restored RNG"))
    result = execute(request, loader)
    assert result.status == "unsupported"
    assert "source turn-end" in result.error.reason
    assert result.state_delta is result.rng_transition is None


def test_immune_condition_does_not_run_incapacitation_cleanup(monkeypatch):
    request, handle, live, loader = attack_concentration_case(mixed=True, hp=1, pc=True)
    live.initiative[-1] = live.initiative[-1].model_copy(
        update={"condition_immunities": ["unconscious"]}
    )
    snapshot = capture_combat_snapshot(
        live,
        grid=GridScene(width=3, height=3),
        world_version=7,
        combat_id=request.state_snapshot.combat_state.combat_id,
        inventory_state=request.state_snapshot.inventory_state,
        resource_state=request.state_snapshot.resource_state,
        casting_state=request.state_snapshot.casting_state,
    )
    request = request.model_copy(update={"state_snapshot": snapshot})
    asyncio.run(orch.submit_player_intent(handle, ATTACKER, request.payload))
    isolate(monkeypatch)
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    after = apply_candidate(snapshot, result)
    assert after.effect_states == snapshot.effect_states
    assert after.combat_state.concentration_chain == snapshot.combat_state.concentration_chain
    assert not after.character_states[-1].conditions
    passed, events = pass_after_attack(request, result, after, loader)
    assert events[: len(live.event_log)] == tuple(live.event_log)
    assert [e.type for e in events[len(live.event_log) :]] == [
        "turn_phase",
        "save_rolled",
        "turn_ended",
        "turn_started",
        "turn_phase",
        "death_save_started",
        "death_save_rolled",
        "turn_phase",
        "turn_ended",
        "round_ended",
        "round_started",
        "turn_phase",
        "turn_started",
        "turn_phase",
    ]
    saves = [e for e in passed.proposed_events if e.type == "save_rolled"]
    death_saves = [e for e in passed.proposed_events if e.type == "death_save_rolled"]
    assert len(saves) == len(death_saves) == 1
    rng = result.rng_transition.next_state.restore()
    assert saves[0].natural == rng.randint(1, 20)
    assert death_saves[0].natural == rng.randint(1, 20)
    assert passed.rng_transition.next_state == RNGState.capture(rng)
    next_turn = apply_candidate(after, passed)
    assert next_turn.effect_states == snapshot.effect_states
    assert next_turn.combat_state.concentration_chain == snapshot.combat_state.concentration_chain
    assert next_turn.combat_state.concentration_rounds_remaining[FOE] == 9
    assert next_turn.combat_state.current_turn_index == 0
    assert after.character_states[0].action_available is False
    assert next_turn.character_states[0].action_available is True
    pending = next_request(
        request,
        passed,
        next_turn,
        command_id="attack:pass-to-dying-source",
        payload=CombatIntentPayload(intent_type="pass"),
    ).model_copy(update={"actor_id": HERO})
    refused = execute(pending, loader)
    assert refused.status == "rejected"
    assert refused.error.code == "not_actor_turn"
    assert refused.state_delta is refused.rng_transition is None
