"""Exercise converted elapsed spell clocks through the stateless Pass wire."""

from functools import cache
from json import dumps

import pytest

from dnd5e_engine.effect_identity import allocate_effect_instance_id, effect_identity
from dnd5e_engine.evaluation_contracts import RuleEvaluationRequest, RuleEvaluationResult
from dnd5e_engine.evaluation_delta import (
    ActionBudgetUpdate,
    CombatDurationClockUpdate,
    EffectLifecycleUpdate,
)
from dnd5e_engine.evaluation_duration_clock import convert_elapsed_duration
from dnd5e_engine.evaluation_ruleset import (
    RulesetOverlay,
    SpellDurationOverlay,
    SpellTurnClock,
    freeze_ruleset,
    get_default_ruleset,
)
from dnd5e_engine.evaluation_speed_effects import speed_with_effects
from dnd5e_engine.evaluation_state import ConditionRecord
from dnd5e_engine.events import DeathSaveRolled, EffectExpired, TurnEnded, TurnPhase, TurnStarted
from tests.evaluation_support import FOE, HERO
from tests.test_spell_duration_overlay import cast_request as cast_timed_spell
from tests.test_stateless_attack import apply_delta, execute
from tests.test_stateless_spell_speed_effect import adopt, cast_request, next_request
from tests.test_stateless_timed_spells import spell_wire
from tests.test_stateless_turn import turn_case


@cache
def _duration_ruleset(anchor, phase):
    overlay = RulesetOverlay(
        schema_version="ruleset-overlay/1",
        overlay_id="test-real-turn-duration",
        revision="1",
        base_ruleset_id="dnd-2024-srd-5.2.1",
        spell_durations=SpellDurationOverlay(applies_to=("longstrider",), default="canonical"),
        spell_turn_clocks={"longstrider": SpellTurnClock(anchor=anchor, phase=phase)},
    )
    return freeze_ruleset(get_default_ruleset(), overlay=overlay)


@pytest.fixture(scope="module", params=[("source", "turn_end"), ("target", "turn_start")])
def duration_ruleset(request):
    return _duration_ruleset(*request.param)


def with_longstrider(snapshot, ruleset, *, source=HERO, target=FOE, seconds=1, first=False):
    spell = ruleset.get_spell("longstrider")
    wire, _ = spell_wire(spell)
    cast = cast_timed_spell(spell, ruleset, wire)
    effect = cast.effect.model_copy(
        update={
            "target_id": target,
            "origin": f"cast:longstrider:{source}",
            "effect_instance_id": allocate_effect_instance_id(
                snapshot.session_id, "fixture-elapsed-cast", len(snapshot.effect_states)
            ),
        }
    )
    clock = convert_elapsed_duration(
        ruleset,
        spell_id="longstrider",
        identity=effect_identity(effect),
        source_actor_id=source,
        remaining_seconds=seconds,
    )
    assert clock is not None
    effects = (effect, *snapshot.effect_states) if first else (*snapshot.effect_states, effect)
    ledger = snapshot.combat_state.movement_ledgers[target]
    return snapshot.model_copy(
        update={
            "effect_states": effects,
            "duration_clocks": (*snapshot.duration_clocks, clock),
            "character_states": tuple(
                actor.model_copy(
                    update={
                        "movement_remaining": ledger.remaining(
                            speed_with_effects(actor, effects, ledger.active_mode)
                        )
                    }
                )
                if actor.entity_id == target
                else actor
                for actor in snapshot.character_states
            ),
        }
    ), clock


def submit_pass(request, snapshot, ruleset, *, actor_id=HERO, command_id="pass-duration"):
    wire = request.model_dump(mode="json")
    wire.update(
        actor_id=actor_id,
        command_id=command_id,
        payload={"intent_type": "pass"},
        state_snapshot=snapshot.model_dump(mode="json"),
        ruleset_binding=ruleset.binding.model_dump(mode="json"),
    )
    fixed = RuleEvaluationRequest.model_validate_json(dumps(wire))
    result = execute(fixed, ruleset)
    return fixed, result


def adopt_duration(snapshot, result):
    updates = tuple(
        op for op in result.state_delta.operations if isinstance(op, CombatDurationClockUpdate)
    )
    ordinary = result.state_delta.model_copy(
        update={
            "operations": tuple(op for op in result.state_delta.operations if op not in updates)
        }
    )
    adopted = apply_delta(snapshot, result.model_copy(update={"state_delta": ordinary}))
    clocks = {clock.identity: clock for clock in snapshot.duration_clocks}
    effects = {effect_identity(effect): effect for effect in snapshot.effect_states}
    for operation in updates:
        identity = operation.expected.identity
        assert operation.expected == clocks[identity]
        if operation.value is None:
            del clocks[identity]
            del effects[identity]
        else:
            clocks[identity] = operation.value
    return adopted.model_copy(
        update={"effect_states": tuple(effects.values()), "duration_clocks": tuple(clocks.values())}
    )


def test_pass_decrements_matching_real_boundary_and_expires_before_next_budget(duration_ruleset):
    request = cast_request()
    snapshot, initial = with_longstrider(request.state_snapshot, duration_ruleset, seconds=7)
    fixed, first = submit_pass(request, snapshot, duration_ruleset)
    assert first.status == "accepted", first.error
    assert first == RuleEvaluationResult.model_validate_json(first.model_dump_json())
    (advance,) = [
        op for op in first.state_delta.operations if isinstance(op, CombatDurationClockUpdate)
    ]
    assert advance.expected == initial
    assert advance.value.remaining_rounds == 1
    expected_serial = snapshot.combat_state.turn_serial + int(initial.phase == "turn_start")
    assert advance.value.last_consumed_turn_serial == expected_serial
    assert not any(isinstance(event, EffectExpired) for event in first.proposed_events)

    active = adopt_duration(snapshot, first)
    next_pass = next_request(fixed, active, first, "pass")
    other = execute(next_pass, duration_ruleset)
    assert other.status == "accepted", other.error
    assert not any(isinstance(op, CombatDurationClockUpdate) for op in other.state_delta.operations)
    active = adopt_duration(active, other)

    final_pass = next_request(next_pass, active, other, "pass")
    last = execute(final_pass, duration_ruleset)
    assert last.status == "accepted", last.error
    (expire,) = [
        op for op in last.state_delta.operations if isinstance(op, CombatDurationClockUpdate)
    ]
    assert expire.expected == advance.value
    assert expire.value is None
    boundary = next(
        index
        for index, event in enumerate(last.proposed_events)
        if isinstance(event, TurnPhase)
        and event.actor_id == initial.anchor_actor_id
        and event.phase == initial.phase
    )
    expires = last.proposed_events[boundary + 1]
    assert isinstance(expires, EffectExpired)
    assert expires.identity == initial.identity
    assert expires.reason == "duration"
    if initial.phase == "turn_end":
        assert isinstance(last.proposed_events[boundary + 2], TurnEnded)
        upcoming = next(
            i for i, event in enumerate(last.proposed_events) if isinstance(event, TurnStarted)
        )
        assert boundary + 1 < upcoming
    (budget,) = [
        op
        for op in last.state_delta.operations
        if isinstance(op, ActionBudgetUpdate) and op.actor_id == FOE
    ]
    assert budget.value.movement_remaining == next(
        actor.base_speed for actor in snapshot.character_states if actor.entity_id == FOE
    )
    adopted = adopt_duration(active, last)
    assert not adopted.effect_states
    assert not adopted.duration_clocks


def test_pass_rejects_clock_for_different_bound_anchor(duration_ruleset):
    request = cast_request()
    snapshot, clock = with_longstrider(request.state_snapshot, duration_ruleset)
    wrong = HERO if clock.anchor_actor_id == FOE else FOE
    broken = snapshot.model_copy(
        update={"duration_clocks": (clock.model_copy(update={"anchor_actor_id": wrong}),)}
    )
    _, result = submit_pass(request, broken, duration_ruleset)
    assert result.status == "unsupported"
    assert "bound elapsed duration or boundary" in result.error.reason
    assert result.state_delta is None
    assert not result.proposed_events


@pytest.mark.parametrize("converted_first", [False, True])
def test_native_and_converted_effects_expire_in_authority_order(converted_first):
    ruleset = _duration_ruleset("target", "turn_start")
    request = cast_request()
    native = execute(request, get_default_ruleset())
    assert native.status == "accepted", native.error
    with_native = adopt(request.state_snapshot, native)
    snapshot, _ = with_longstrider(with_native, ruleset, target=HERO, first=converted_first)
    original_order = [effect_identity(effect) for effect in snapshot.effect_states]
    fixed, first = submit_pass(request, snapshot, ruleset)
    assert first.status == "accepted", first.error
    assert not any(isinstance(event, EffectExpired) for event in first.proposed_events)
    active = adopt_duration(snapshot, first)

    last = execute(next_request(fixed, active, first, "pass"), ruleset)
    assert last.status == "accepted", last.error
    assert [
        event.identity for event in last.proposed_events if isinstance(event, EffectExpired)
    ] == original_order
    assert [
        op.expected.identity if isinstance(op, CombatDurationClockUpdate) else op.identity
        for op in last.state_delta.operations
        if isinstance(op, (CombatDurationClockUpdate, EffectLifecycleUpdate))
    ] == original_order


def test_one_pass_aggregates_multiple_actual_consumptions_after_entry_death_save():
    ruleset = _duration_ruleset("target", "turn_start")
    request = cast_request(seed=9)
    previous, _, _ = turn_case(npc=True, dying=True, seed=9)
    dying = next(a for a in previous.state_snapshot.character_states if a.entity_id == HERO)
    incapacitated = ConditionRecord.model_validate(
        dying.conditions[0].model_copy(update={"condition": "incapacitated"})
    )
    original_snapshot = request.state_snapshot
    combat = original_snapshot.combat_state
    base = original_snapshot.model_copy(
        update={
            "character_states": tuple(
                a.model_copy(
                    update={
                        "conditions": dying.conditions,
                        "hp_current": 0,
                        "movement_remaining": 0,
                        "death_saves": dying.death_saves,
                    }
                    if a.entity_id == HERO
                    else {"conditions": [incapacitated]}
                )
                for a in original_snapshot.character_states
            ),
            "combat_state": combat.model_copy(
                update={"current_turn_index": combat.initiative_ids.index(FOE)}
            ),
        }
    )
    snapshot, original = with_longstrider(base, ruleset, source=FOE, target=HERO, seconds=7)
    _, result = submit_pass(request, snapshot, ruleset, actor_id=FOE)
    assert result.status == "accepted", result.error
    events = result.proposed_events
    hero_starts = [
        i
        for i, event in enumerate(events)
        if isinstance(event, TurnPhase) and event.actor_id == HERO and event.phase == "turn_start"
    ]
    (first, final) = hero_starts
    (expired,) = [i for i, event in enumerate(events) if isinstance(event, EffectExpired)]
    assert first < final < expired
    assert any(isinstance(event, DeathSaveRolled) for event in events[final + 1 : expired])
    (operation,) = [
        op for op in result.state_delta.operations if isinstance(op, CombatDurationClockUpdate)
    ]
    assert operation.expected == original
    assert operation.expected.remaining_rounds == 2
    assert operation.value is None
