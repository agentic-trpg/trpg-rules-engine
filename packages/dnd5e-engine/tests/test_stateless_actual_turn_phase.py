"""Validate fixed actual Turn proposals and guarded sequential adoption."""

from copy import deepcopy

import pytest

from dnd5e_engine import evaluation_turn
from dnd5e_engine.evaluation_computation import CombatComputation
from dnd5e_engine.evaluation_contracts import RuleEvaluationResult
from dnd5e_engine.evaluation_delta import CombatDurationClockUpdate
from dnd5e_engine.evaluation_rng import RNGState
from dnd5e_engine.evaluation_ruleset import RulesetBindingError, get_default_ruleset
from dnd5e_engine.evaluation_state import DeathSaveRecord
from dnd5e_engine.evaluation_turn import evaluate_combat_outcome, evaluate_turn_phase
from dnd5e_engine.events import (
    DamageApplied,
    Death,
    DeathSaveRolled,
    EffectExpired,
    RoundEnded,
    RoundStarted,
    SaveRolled,
    TurnEnded,
    TurnStarted,
)
from tests.evaluation_support import FOE, HERO, synthetic_loader
from tests.test_stateless_attack import apply_delta
from tests.test_stateless_elapsed_duration_clock import (
    _duration_ruleset,
    adopt_duration,
    with_longstrider,
)
from tests.test_stateless_hold_poison_turn import paired_case
from tests.test_stateless_spell_speed_effect import cast_request
from tests.test_stateless_turn import turn_case
from tests.test_stateless_turn_burning import burning_case, with_burning


def phase(
    request,
    loader,
    actor_id,
    kind,
    started,
    *,
    snapshot=None,
    rng_context=None,
    opening=False,
    flow_owner="legacy",
):
    return evaluate_turn_phase(
        snapshot or request.state_snapshot,
        actor_id=actor_id,
        phase=kind,
        started_turn_serial=started,
        schema_version=request.schema_version,
        ruleset_binding=request.ruleset_binding,
        rng_context=rng_context or request.rng_context,
        loader=loader,
        opening=opening,
        flow_owner=flow_owner,
    )


def adopt(snapshot, result):
    assert result.evaluation["status"] == "accepted", result.evaluation["error"]
    assert result.candidate_state is not None
    proposal = RuleEvaluationResult.model_construct(**result.evaluation)
    adopt_delta = adopt_duration if snapshot.duration_clocks else apply_delta
    assert adopt_delta(snapshot, proposal) == result.candidate_state
    return result.candidate_state


def test_host_supplies_next_actual_cursor_and_opening_is_single_boundary():
    request, _, _ = turn_case()
    loader = synthetic_loader()
    snapshot = request.state_snapshot
    initial = phase(request, loader, HERO, "turn_start", None, opening=True)
    started = adopt(snapshot, initial)
    state = started.combat_state
    assert initial.actor_can_act is initial.actor_is_alive is True
    assert initial.mechanical_outcome is None
    assert initial.boundary.world_version == snapshot.world_version
    assert initial.boundary.combat_id == state.combat_id
    assert initial.boundary.ruleset_binding == request.ruleset_binding
    assert (initial.boundary.current_turn_index, initial.boundary.turn_serial) == (0, 1)
    assert [
        type(event)
        for event in initial.evaluation["proposed_events"]
        if isinstance(event, (RoundStarted, RoundEnded, TurnStarted, TurnEnded))
    ] == [RoundStarted, TurnStarted]
    assert not initial.evaluation["rng_transition"].state_changed

    end = phase(request, loader, HERO, "turn_end", 1, snapshot=started)
    ended = adopt(started, end)
    assert end.actor_can_act is None
    assert [
        event.actor_id
        for event in end.evaluation["proposed_events"]
        if isinstance(event, TurnEnded)
    ] == [HERO]
    assert ended.combat_state.last_ended_turn == (1, HERO)
    assert ended.combat_state.current_turn_index == 0
    assert ended.combat_state.turn_serial == 1
    incoming = ended.model_copy(
        update={
            "combat_state": ended.combat_state.model_copy(
                update={"current_turn_index": 1, "turn_serial": 2}
            )
        }
    )
    next_turn = phase(request, loader, FOE, "turn_start", 1, snapshot=incoming)
    candidate = adopt(incoming, next_turn)
    assert candidate.combat_state.round_number == 1
    assert candidate.combat_state.turn_serial == 2
    assert candidate.combat_state.current_turn_index == 1
    assert next_turn.progress == initial.progress


@pytest.mark.parametrize("flow_owner", ["legacy", "sm"])
@pytest.mark.parametrize(
    ("kind", "actor", "serial", "opening", "expected"),
    [
        ("turn_start", FOE, None, True, "not_actor_turn"),
        ("turn_start", HERO, 1, True, "turn.opening_state"),
        ("turn_start", HERO, None, False, "turn.start_serial"),
        ("turn_end", HERO, None, False, "turn.end_serial"),
        ("turn_end", HERO, 1, True, "turn.end_serial"),
    ],
)
def test_wrong_or_unentered_boundary_does_not_propose_changes(
    kind, actor, serial, opening, expected, flow_owner
):
    request, _, _ = turn_case()
    original = deepcopy(request)
    result = phase(
        request, synthetic_loader(), actor, kind, serial, opening=opening, flow_owner=flow_owner
    )
    assert result.evaluation["status"] == "rejected"
    assert result.evaluation["error"].code == expected
    assert result.evaluation["state_delta"] is result.evaluation["rng_transition"] is None
    assert result.evaluation["proposed_events"] == ()
    assert result.candidate_state is result.progress is None
    assert request == original


@pytest.mark.parametrize("flow_owner", ["legacy", "sm"])
@pytest.mark.parametrize("stable", [False, True])
def test_zero_hp_start_rolls_only_an_eligible_death_save_before_burning(stable, flow_owner):
    request, loader = burning_case(dying=True, hp=0, seed=0)
    snapshot = request.state_snapshot
    snapshot = snapshot.model_copy(
        update={
            "combat_state": snapshot.combat_state.model_copy(update={"current_turn_index": 0}),
            "character_states": tuple(
                actor.model_copy(
                    update={"death_saves": DeathSaveRecord(successes=3, failures=0, is_stable=True)}
                )
                if stable and actor.entity_id == HERO
                else actor
                for actor in snapshot.character_states
            ),
        }
    )
    result = phase(
        request,
        loader,
        HERO,
        "turn_start",
        None,
        snapshot=snapshot,
        opening=True,
        flow_owner=flow_owner,
    )
    adopted = adopt(snapshot, result)
    if flow_owner == "sm":
        assert result.actor_can_act is result.mechanical_outcome is None
        actor = next(actor for actor in adopted.character_states if actor.entity_id == HERO)
        assert bool(result.action_blocking_conditions) == actor.is_alive
        assert not any(
            isinstance(event, RoundStarted) for event in result.evaluation["proposed_events"]
        )
    events = result.evaluation["proposed_events"]
    assert [
        type(event) for event in events if isinstance(event, (DeathSaveRolled, DamageApplied))
    ] == ([DamageApplied] if stable else [DeathSaveRolled, DamageApplied])
    assert not result.actor_can_act
    assert not any(isinstance(event, TurnEnded) for event in events)
    result.evaluation["rng_transition"].verify_input(request.rng_context)


def test_stable_zero_hp_with_no_other_roll_keeps_random_stream():
    request, _, _ = turn_case(dying=True, successes=3, stable=True)
    result = phase(request, synthetic_loader(), HERO, "turn_start", None, opening=True)
    adopt(request.state_snapshot, result)
    assert result.actor_is_alive is True
    assert result.actor_can_act is False
    assert not result.evaluation["rng_transition"].state_changed


def test_a_mismatched_binding_fails_without_changing_snapshot_or_random_input():
    request, _, _ = turn_case()
    original = deepcopy(request)
    with pytest.raises(RulesetBindingError):
        phase(request, get_default_ruleset(), HERO, "turn_start", None, opening=True)
    assert request == original


def test_turn_end_saves_keep_the_cursor_and_return_their_own_random_progress():
    request, loader = paired_case(poison_first=True, seed=5)
    snapshot = request.state_snapshot
    state = snapshot.combat_state
    result = phase(request, loader, request.actor_id, "turn_end", state.turn_serial)
    assert result.evaluation["status"] == "accepted", result.evaluation["error"]
    candidate = result.candidate_state
    events = result.evaluation["proposed_events"]
    assert len([event for event in events if isinstance(event, SaveRolled)]) == 2
    assert isinstance(events[-1], TurnEnded)
    assert not any(isinstance(event, TurnStarted) for event in events)
    assert candidate.combat_state.current_turn_index == state.current_turn_index
    assert candidate.combat_state.turn_serial == state.turn_serial
    assert candidate.combat_state.last_ended_turn == (state.round_number, request.actor_id)
    rng = request.rng_context.state.restore()
    rng.randint(1, 20)
    rng.randint(1, 20)
    assert result.evaluation["rng_transition"].next_state == RNGState.capture(rng)


def test_actual_death_ends_two_cross_target_clocks_before_later_start_and_close():
    loader = _duration_ruleset("source", "turn_end")
    request = cast_request()
    snapshot, first = with_longstrider(
        request.state_snapshot, loader, source=HERO, target=FOE, seconds=14
    )
    snapshot, second = with_longstrider(snapshot, loader, source=HERO, target=FOE, seconds=8)
    request = with_burning(
        request.model_copy(update={"state_snapshot": snapshot, "ruleset_binding": loader.binding}),
        loader,
        FOE,
        HERO,
        hp=0,
    )
    # In the admitted fixture, use the actual 0-HP actor records and seed
    # from an ordinary dying encounter. The first failed save is now fatal.
    dying, _, _ = turn_case(dying=True, failures=2, seed=1)
    dying_actor = next(
        actor for actor in dying.state_snapshot.character_states if actor.entity_id == HERO
    )
    snapshot = request.state_snapshot
    snapshot = snapshot.model_copy(
        update={
            "character_states": tuple(
                actor.model_copy(
                    update={
                        "conditions": dying_actor.conditions,
                        "death_saves": DeathSaveRecord(successes=0, failures=2, is_stable=False),
                    }
                )
                if actor.entity_id == HERO
                else actor
                for actor in snapshot.character_states
            )
        }
    )
    original = deepcopy(snapshot)
    result = phase(
        request,
        loader,
        HERO,
        "turn_start",
        None,
        snapshot=snapshot,
        rng_context=dying.rng_context,
        opening=True,
    )
    started = adopt(snapshot, result)
    assert result.actor_is_alive is result.actor_can_act is False
    assert result.mechanical_outcome == "defeat_tpk"
    events = result.evaluation["proposed_events"]
    relevant = [
        e for e in events if isinstance(e, (DeathSaveRolled, Death, EffectExpired, DamageApplied))
    ]
    assert [type(event) for event in relevant] == [
        DeathSaveRolled,
        Death,
        EffectExpired,
        EffectExpired,
    ]
    assert [event.effect_instance_id for event in relevant[2:]] == [
        first.identity[-1],
        second.identity[-1],
    ]
    assert [event.reason for event in relevant[2:]] == ["source_dead", "source_dead"]
    clock_ops = [
        op
        for op in result.evaluation["state_delta"].operations
        if isinstance(op, CombatDurationClockUpdate)
    ]
    assert [(op.expected, op.value) for op in clock_ops] == [(first, None), (second, None)]
    assert not started.duration_clocks
    assert [effect.id for effect in started.effect_states] == ["effect:burning."]
    assert snapshot == original
    assert (
        evaluate_combat_outcome(started, ruleset_binding=loader.binding, loader=loader)
        == "defeat_tpk"
    )

    following_rng = dying.rng_context.model_copy(
        update={
            "state": result.evaluation["rng_transition"].next_state,
        }
    )
    end = phase(request, loader, HERO, "turn_end", 1, snapshot=started, rng_context=following_rng)
    ended = adopt(started, end)
    assert end.actor_is_alive is False
    assert end.evaluation["rng_transition"].input_state == following_rng.state
    assert not end.evaluation["rng_transition"].state_changed
    assert not any(isinstance(event, EffectExpired) for event in end.evaluation["proposed_events"])
    duplicate = phase(request, loader, HERO, "turn_end", 1, snapshot=ended)
    assert duplicate.evaluation["error"].code == "turn.already_ended"


def test_sm_owns_flow_even_when_first_actual_turn_skips_a_cursor_or_follows_time(monkeypatch):
    request, _, _ = turn_case()
    loader = synthetic_loader()
    snapshot = request.state_snapshot

    def forbidden(*args, **kwargs):
        pytest.fail("host-owned phase attempted to classify encounter flow")

    monkeypatch.setattr(evaluation_turn, "_snapshot_outcome", forbidden)
    monkeypatch.setattr(CombatComputation, "actor_can_act", forbidden)
    monkeypatch.setattr(CombatComputation, "has_terminal_outcome", forbidden)
    initial = snapshot.model_copy(
        update={"combat_state": snapshot.combat_state.model_copy(update={"current_turn_index": 1})}
    )
    start = phase(
        request, loader, FOE, "turn_start", None, snapshot=initial, opening=True, flow_owner="sm"
    )
    started = adopt(initial, start)
    assert start.actor_is_alive is True
    assert start.action_blocking_conditions == ()
    assert [
        (type(event), getattr(event, "actor_id", None))
        for event in start.evaluation["proposed_events"]
        if isinstance(event, (RoundStarted, RoundEnded, TurnStarted, TurnEnded))
    ] == [(TurnStarted, FOE)]
    end = phase(request, loader, FOE, "turn_end", 1, snapshot=started, flow_owner="sm")
    ended = adopt(started, end)
    after_time = ended.model_copy(
        update={
            "world_version": ended.world_version + 2,
            "combat_state": ended.combat_state.model_copy(
                update={"current_turn_index": 0, "turn_serial": 2, "round_number": 2}
            ),
        }
    )
    successor = phase(request, loader, HERO, "turn_start", 1, snapshot=after_time, flow_owner="sm")
    adopt(after_time, successor)
    assert successor.boundary.world_version == after_time.world_version
    assert (successor.boundary.round_number, successor.boundary.turn_serial) == (2, 2)
    assert successor.actor_can_act is successor.mechanical_outcome is None
