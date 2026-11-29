"""First actual Turn entry against fixed combat and random-stream facts."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from dnd5e_engine.evaluation_delta import CombatDurationClockUpdate
from dnd5e_engine.evaluation_ruleset import get_default_ruleset
from dnd5e_engine.evaluation_turn import evaluate_opening_turn
from dnd5e_engine.events import (
    DamageApplied,
    DeathSaveRolled,
    EffectExpired,
    IntentSubmitted,
    RoundEnded,
    RoundStarted,
    TurnEnded,
    TurnPhase,
    TurnStarted,
)
from tests.evaluation_support import FOE, HERO, synthetic_loader
from tests.test_stateless_attack import apply_delta
from tests.test_stateless_elapsed_duration_clock import _duration_ruleset, with_longstrider
from tests.test_stateless_spell_speed_effect import cast_request
from tests.test_stateless_turn import turn_case
from tests.test_stateless_turn_burning import burning_case


def evaluate_opening(request, loader, snapshot=None):
    return evaluate_opening_turn(
        snapshot if snapshot is not None else request.state_snapshot,
        schema_version=request.schema_version,
        ruleset_binding=request.ruleset_binding,
        rng_context=request.rng_context,
        loader=loader,
    )


def test_ordinary_first_turn_starts_round_one_at_serial_one():
    request, _, _ = turn_case()
    before = deepcopy(request)
    result = evaluate_opening(request, synthetic_loader())
    assert result.evaluation["status"] == "accepted", result.evaluation["error"]
    assert result.evaluation["proposed_events"] == (
        RoundStarted(round_number=1),
        TurnPhase(actor_id=None, phase="round_start", round_number=1),
        TurnStarted(actor_id=HERO),
        TurnPhase(actor_id=HERO, phase="turn_start", round_number=1),
    )
    assert result.candidate_state.combat_state.turn_serial == 1
    assert result.candidate_state.combat_state.last_ended_turn is None
    assert not result.evaluation["rng_transition"].state_changed
    assert result == evaluate_opening(request, synthetic_loader())
    assert request == before


@pytest.mark.parametrize(
    ("seed", "dying", "hit_points", "expected"),
    [(5, True, 0, [DeathSaveRolled, DamageApplied]), (0, False, 1, [DamageApplied])],
)
def test_first_burning_turn_adopts_entry_life_before_damage(seed, dying, hit_points, expected):
    request, loader = burning_case(hp=hit_points, dying=dying, seed=seed)
    snapshot = request.state_snapshot
    snapshot = snapshot.model_copy(
        update={"combat_state": snapshot.combat_state.model_copy(update={"current_turn_index": 0})}
    )
    before = deepcopy(snapshot)
    result = evaluate_opening(request, loader, snapshot)
    evaluation = result.evaluation
    assert evaluation["status"] == "accepted", evaluation["error"]
    events = evaluation["proposed_events"]
    assert [type(e) for e in events if isinstance(e, (DeathSaveRolled, DamageApplied))] == expected
    assert [e.actor_id for e in events if isinstance(e, TurnStarted)] == [HERO, FOE]
    assert [e.actor_id for e in events if isinstance(e, TurnEnded)] == [HERO]
    assert not any(isinstance(e, (IntentSubmitted, RoundEnded)) for e in events)
    candidate = result.candidate_state
    assert candidate.combat_state.turn_serial == 2
    assert candidate.combat_state.last_ended_turn == (1, HERO)
    assert candidate.effect_states == snapshot.effect_states
    assert apply_delta(snapshot, SimpleNamespace(**evaluation)) == candidate
    assert evaluation["rng_transition"].state_changed
    evaluation["rng_transition"].verify_input(request.rng_context)
    assert snapshot == before


@pytest.mark.parametrize("seconds", [1, 7])
def test_first_turn_consumes_converted_effect_on_the_initial_serial(seconds):
    request = cast_request()
    ruleset = _duration_ruleset("target", "turn_start")
    request = request.model_copy(update={"ruleset_binding": ruleset.binding})
    snapshot, clock = with_longstrider(
        request.state_snapshot, ruleset, source=FOE, target=HERO, seconds=seconds
    )
    result = evaluate_opening(request, ruleset, snapshot)
    evaluation = result.evaluation
    assert evaluation["status"] == "accepted", evaluation["error"]
    (update,) = [
        op
        for op in evaluation["state_delta"].operations
        if isinstance(op, CombatDurationClockUpdate)
    ]
    assert update.expected == clock
    assert result.candidate_state.combat_state.turn_serial == 1
    hero = next(
        actor for actor in result.candidate_state.character_states if actor.entity_id == HERO
    )
    expires = [e for e in evaluation["proposed_events"] if isinstance(e, EffectExpired)]
    if seconds == 1:
        assert update.value is None
        assert hero.movement_remaining == hero.base_speed
        target_id, effect_id, origin, instance_id = clock.identity
        assert expires == [
            EffectExpired(
                target_id=target_id,
                effect_id=effect_id,
                origin=origin,
                effect_instance_id=instance_id,
                reason="duration",
            )
        ]
        assert not result.candidate_state.duration_clocks
        assert all(
            effect.effect_instance_id != instance_id
            for effect in result.candidate_state.effect_states
        )
        return
    assert update.value.remaining_rounds == 1
    assert update.value.last_consumed_turn_serial == 1
    assert hero.movement_remaining == hero.base_speed + 10
    assert not expires
    already_entered = evaluate_opening(request, ruleset, result.candidate_state)
    assert already_entered.evaluation["status"] == "rejected"
    assert already_entered.evaluation["proposed_events"] == ()
    assert already_entered.evaluation["rng_transition"] is None
    assert already_entered.candidate_state is None


def test_opening_preserves_an_elapsed_passive_without_a_turn_clock():
    request = cast_request()
    ruleset = get_default_ruleset()
    request = request.model_copy(update={"ruleset_binding": ruleset.binding})
    snapshot, _ = with_longstrider(
        request.state_snapshot,
        _duration_ruleset("target", "turn_start"),
        source=FOE,
        target=HERO,
        seconds=1,
    )
    snapshot = snapshot.model_copy(update={"duration_clocks": ()})
    result = evaluate_opening(request, ruleset, snapshot)
    assert result.evaluation["status"] == "accepted", result.evaluation["error"]
    assert result.candidate_state.effect_states == snapshot.effect_states
    hero = next(
        actor for actor in result.candidate_state.character_states if actor.entity_id == HERO
    )
    assert hero.movement_remaining == hero.base_speed + 10
