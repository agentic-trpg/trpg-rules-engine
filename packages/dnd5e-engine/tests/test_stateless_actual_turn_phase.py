"""Validate fixed actual Turn proposals and guarded sequential adoption."""

from copy import deepcopy
from dataclasses import replace

import pytest
from dnd5e_srd_data import MemoryAssetLoader
from dnd5e_srd_data.schema.common import PassiveEffect, SaveActivity

from dnd5e_engine import evaluation_turn
from dnd5e_engine.activities.effects import bind_effect_lifecycle, passive_effect_to_active_effect
from dnd5e_engine.effect_lifecycle import conditions_after_effect_application, effect_identity
from dnd5e_engine.evaluation_actual_phase import ActualPhaseComputation
from dnd5e_engine.evaluation_computation import CombatComputation
from dnd5e_engine.evaluation_contracts import RuleEvaluationResult
from dnd5e_engine.evaluation_delta import CombatDurationClockUpdate, EffectLifecycleUpdate
from dnd5e_engine.evaluation_effects import EffectState, effect_state
from dnd5e_engine.evaluation_haste_delta import application_clock
from dnd5e_engine.evaluation_region_effect import plan_region_effect_transition
from dnd5e_engine.evaluation_rng import RNGState
from dnd5e_engine.evaluation_ruleset import (
    RulesetBindingError,
    get_default_ruleset,
    ruleset_binding,
)
from dnd5e_engine.evaluation_state import (
    ConditionLink,
    ConditionRecord,
    DeathSaveRecord,
    LifecycleRecord,
)
from dnd5e_engine.evaluation_turn import evaluate_combat_outcome, evaluate_turn_phase
from dnd5e_engine.events import (
    ConditionRemoved,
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
from tests.evaluation_support import FOE, HERO, WEAPON, synthetic_loader
from tests.test_stateless_attack import apply_delta
from tests.test_stateless_effect_lifecycle import effect_case
from tests.test_stateless_elapsed_duration_clock import (
    _duration_ruleset,
    adopt_duration,
    with_longstrider,
)
from tests.test_stateless_haste import haste_case, step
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
    effect_instance_ids=None,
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
        effect_instance_ids=effect_instance_ids,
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
    if flow_owner == "sm":
        canonical = get_default_ruleset()
        loader = MemoryAssetLoader(
            items=[loader.get_item(WEAPON), loader.get_item("alchemists-fire")],
            conditions=[
                canonical.get_condition(name) for name in ("unconscious", "incapacitated", "prone")
            ],
        )
        request = request.model_copy(update={"ruleset_binding": ruleset_binding(loader)})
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


@pytest.mark.parametrize("flow_owner", ["legacy", "sm"])
def test_turn_end_saves_keep_the_cursor_and_return_their_own_random_progress(flow_owner):
    request, loader = paired_case(poison_first=True, seed=5)
    snapshot = request.state_snapshot
    state = snapshot.combat_state
    result = phase(
        request, loader, request.actor_id, "turn_end", state.turn_serial, flow_owner=flow_owner
    )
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


@pytest.mark.parametrize("flow_owner", ["legacy", "sm"])
def test_actual_death_ends_two_cross_target_clocks_before_later_start_and_close(flow_owner):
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
        flow_owner=flow_owner,
    )
    started = adopt(snapshot, result)
    assert result.actor_is_alive is False
    assert result.actor_can_act is (False if flow_owner == "legacy" else None)
    assert result.mechanical_outcome == ("defeat_tpk" if flow_owner == "legacy" else None)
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
    end = phase(
        request,
        loader,
        HERO,
        "turn_end",
        1,
        snapshot=started,
        rng_context=following_rng,
        flow_owner=flow_owner,
    )
    ended = adopt(started, end)
    assert end.actor_is_alive is False
    assert end.evaluation["rng_transition"].input_state == following_rng.state
    assert not end.evaluation["rng_transition"].state_changed
    assert not any(isinstance(event, EffectExpired) for event in end.evaluation["proposed_events"])
    duplicate = phase(request, loader, HERO, "turn_end", 1, snapshot=ended, flow_owner=flow_owner)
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


@pytest.mark.parametrize(
    ("definition_mode", "blocking"),
    [
        ("canonical", ("incapacitated",)),
        ("modified", ()),
        ("absent", None),
    ],
)
def test_sm_blockers_read_the_bound_condition_and_legacy_still_uses_compiled_rules(
    monkeypatch, definition_mode, blocking
):
    request, _, _ = turn_case()
    original = get_default_ruleset().get_condition("incapacitated")
    loaded = [] if definition_mode == "absent" else [original]
    if definition_mode == "modified":
        loaded = [original.model_copy(update={"effects": []})]
    loader = MemoryAssetLoader(items=[synthetic_loader().get_item(WEAPON)], conditions=loaded)
    condition = ConditionRecord(
        condition="incapacitated",
        source_entity_id="implied:event",
        scope="combat",
        duration_rounds=None,
        save_dc=None,
        applied_round=1,
        exhaustion_level=1,
        source_effect_id=None,
    )
    snapshot = request.state_snapshot
    snapshot = snapshot.model_copy(
        update={
            "character_states": tuple(
                actor.model_copy(update={"conditions": [condition]})
                if actor.entity_id == HERO
                else actor
                for actor in snapshot.character_states
            )
        }
    )
    request = request.model_copy(update={"ruleset_binding": ruleset_binding(loader)})
    legacy = phase(request, loader, HERO, "turn_start", None, opening=True, snapshot=snapshot)
    assert legacy.evaluation["status"] == "accepted"
    assert legacy.actor_can_act is False
    if blocking is None:
        monkeypatch.setattr(
            RNGState, "restore", lambda _: pytest.fail("missing bound condition restored RNG")
        )
    result = phase(
        request, loader, HERO, "turn_start", None, opening=True, flow_owner="sm", snapshot=snapshot
    )
    assert result.action_blocking_conditions == blocking
    if blocking is None:
        assert result.evaluation["status"] == "unsupported"
        assert result.evaluation["error"].code == "turn.condition_binding"
        assert result.evaluation["state_delta"] is result.evaluation["rng_transition"] is None
        assert result.evaluation["proposed_events"] == ()
    else:
        adopt(snapshot, result)
        assert result.actor_can_act is result.mechanical_outcome is None


@pytest.mark.parametrize(
    ("name", "level", "speed_loss"),
    [
        ("exhaustion", 1, 5),
        ("exhaustion", 5, 25),
        ("poisoned", 1, 0),
    ],
)
def test_sm_phases_carry_durable_bound_conditions_without_lifecycle_changes(
    name, level, speed_loss
):
    request, _, _ = turn_case()
    loader = MemoryAssetLoader(
        items=[synthetic_loader().get_item(WEAPON)],
        conditions=[get_default_ruleset().get_condition(name)],
    )
    request = request.model_copy(update={"ruleset_binding": ruleset_binding(loader)})
    snapshot = request.state_snapshot
    actor = next(a for a in snapshot.character_states if a.entity_id == HERO)
    record = ConditionRecord(
        condition=name,
        source_entity_id="npc:123456abcdef",
        scope="session",
        duration_rounds=None,
        save_dc=None,
        applied_round=0,
        exhaustion_level=level,
        source_effect_id=None,
    )
    actor.conditions.append(record)
    start = phase(request, loader, HERO, "turn_start", None, opening=True, flow_owner="sm")
    started = adopt(snapshot, start)
    adopted = next(a for a in started.character_states if a.entity_id == HERO)
    assert adopted.conditions == [record]
    assert adopted.movement_remaining == max(0, actor.base_speed - speed_loss)
    assert start.action_blocking_conditions == ()
    assert not start.evaluation["rng_transition"].state_changed

    end = phase(request, loader, HERO, "turn_end", 1, snapshot=started, flow_owner="sm")
    ended = adopt(started, end)
    assert next(a for a in ended.character_states if a.entity_id == HERO).conditions == [record]
    assert not end.evaluation["rng_transition"].state_changed


@pytest.mark.parametrize(
    ("name", "updates", "error"),
    [
        (
            "poisoned",
            {"source_entity_id": "implied:effect"},
            "condition lacks its exact active effect lineage",
        ),
        ("exhaustion", {"exhaustion_level": 6}, "Exhaustion level contradicts"),
    ],
)
def test_sm_phase_refuses_unresolved_condition_lifecycle_or_life_facts(
    monkeypatch, name, updates, error
):
    request, _, _ = turn_case()
    loader = MemoryAssetLoader(
        items=[synthetic_loader().get_item(WEAPON)],
        conditions=[get_default_ruleset().get_condition(name)],
    )
    request = request.model_copy(update={"ruleset_binding": ruleset_binding(loader)})
    actor = next(a for a in request.state_snapshot.character_states if a.entity_id == HERO)
    record = ConditionRecord(
        condition=name,
        source_entity_id="npc:123456abcdef",
        scope="session",
        duration_rounds=None,
        save_dc=None,
        applied_round=0,
        exhaustion_level=1,
        source_effect_id=None,
    )
    actor.conditions.append(record.model_copy(update=updates))
    monkeypatch.setattr(
        RNGState, "restore", lambda _: pytest.fail("unsupported condition restored RNG")
    )
    result = phase(request, loader, HERO, "turn_start", None, opening=True, flow_owner="sm")
    assert result.evaluation["status"] == "unsupported"
    assert error in result.evaluation["error"].reason
    assert result.evaluation["rng_transition"] is None


@pytest.mark.parametrize("metadata", [{"duration_rounds": 2}, {"save_dc": 12}])
def test_sm_phases_carry_condition_metadata_without_a_declared_boundary(metadata):
    request, _, _ = turn_case()
    loader = MemoryAssetLoader(
        items=[synthetic_loader().get_item(WEAPON)],
        conditions=[get_default_ruleset().get_condition("poisoned")],
    )
    request = request.model_copy(update={"ruleset_binding": ruleset_binding(loader)})
    snapshot = request.state_snapshot
    actor = next(a for a in snapshot.character_states if a.entity_id == HERO)
    record = ConditionRecord(
        condition="poisoned",
        source_entity_id="npc:123456abcdef",
        scope="session",
        duration_rounds=None,
        save_dc=None,
        applied_round=0,
        exhaustion_level=1,
        source_effect_id=None,
    ).model_copy(update=metadata)
    actor.conditions.append(record)
    start = phase(request, loader, HERO, "turn_start", None, opening=True, flow_owner="sm")
    started = adopt(snapshot, start)
    assert next(a for a in started.character_states if a.entity_id == HERO).conditions == [record]
    assert not start.evaluation["rng_transition"].state_changed

    fixed = deepcopy(started)
    end = phase(request, loader, HERO, "turn_end", 1, snapshot=started, flow_owner="sm")
    ended = adopt(started, end)
    assert next(a for a in ended.character_states if a.entity_id == HERO).conditions == [record]
    assert not end.evaluation["rng_transition"].state_changed
    assert started == fixed


def test_sm_phase_expires_cross_target_clock_with_active_haste():
    request, cast_loader = haste_case(target=HERO)
    request, _ = step(request, cast_loader)
    loader = _duration_ruleset("source", "turn_end")
    snapshot, clock = with_longstrider(
        request.state_snapshot, loader, source=FOE, target=HERO, seconds=6
    )
    request = request.model_copy(
        update={"state_snapshot": snapshot, "ruleset_binding": loader.binding}
    )
    original = deepcopy(snapshot)
    state = snapshot.combat_state
    actor_id = state.initiative_ids[state.current_turn_index]
    assert actor_id == FOE
    result = phase(request, loader, actor_id, "turn_end", state.turn_serial, flow_owner="sm")
    assert result.evaluation["status"] == "accepted", result.evaluation["error"]
    after = result.candidate_state
    assert after is not None
    assert after.combat_state.concentration_chain == state.concentration_chain
    assert after.combat_state.concentration_rounds_remaining[FOE] == 9
    assert after.effect_states == snapshot.effect_states[:-1]
    assert after.duration_clocks == ()
    [duration] = [
        op
        for op in result.evaluation["state_delta"].operations
        if isinstance(op, CombatDurationClockUpdate)
    ]
    assert (duration.expected, duration.value) == (clock, None)
    assert snapshot == original


def bound_sunbeam_case():
    request, _, _ = turn_case()
    loader = get_default_ruleset()
    spell = loader.get_spell("sunbeam")
    activity = next(activity for activity in spell.activities if isinstance(activity, SaveActivity))
    reference = next(ref for ref in activity.effects if ref.lifecycle is not None)
    template = next(item for item in spell.passive_effects if item.id == reference.id)
    active = bind_effect_lifecycle(
        passive_effect_to_active_effect(template, target_id=FOE, caster_id=HERO),
        reference.lifecycle,
        source_id=HERO,
        source_kind="spell",
        source_slug=spell.slug,
        activity_id=activity.id,
        save_ability="con",
        save_dc=12,
        is_magical=True,
    )
    effect = effect_state(active).model_copy(update={"effect_instance_id": "test:bound-sunbeam"})
    clock = application_clock(effect, 1, 1)
    snapshot = request.state_snapshot
    before = snapshot.combat_state
    state = before.model_copy(
        update={
            "turn_serial": 2,
            "last_ended_turn": (1, FOE),
            "effect_lifecycles": (clock,),
            "conditions_by_effect": (
                ConditionLink(identity=clock.identity, statuses=sorted(effect.statuses)),
            ),
        }
    )
    characters = tuple(
        actor.model_copy(
            update={
                "conditions": [
                    ConditionRecord.model_validate(c.model_dump())
                    for c in conditions_after_effect_application([], effect.id, effect.statuses)[0]
                ]
            }
        )
        if actor.entity_id == FOE
        else actor
        for actor in snapshot.character_states
    )
    snapshot = snapshot.model_copy(
        update={
            "combat_state": state,
            "character_states": characters,
            "effect_states": (effect,),
        }
    )
    request = request.model_copy(
        update={"state_snapshot": snapshot, "ruleset_binding": loader.binding}
    )
    return request, loader, effect, clock


def test_sm_phase_resolves_a_bound_native_deadline_without_a_legacy_profile():
    request, loader, effect, clock = bound_sunbeam_case()
    snapshot = request.state_snapshot
    state = snapshot.combat_state
    outgoing = snapshot.model_copy(
        update={
            "combat_state": state.model_copy(
                update={
                    "current_turn_index": state.initiative_ids.index(FOE),
                    "turn_serial": 1,
                    "last_ended_turn": None,
                }
            )
        }
    )
    earlier = phase(request, loader, FOE, "turn_end", 1, snapshot=outgoing, flow_owner="sm")
    assert earlier.evaluation["status"] == "accepted", earlier.evaluation["error"]
    assert earlier.candidate_state.effect_states == outgoing.effect_states
    assert not any(
        isinstance(op, EffectLifecycleUpdate) for op in earlier.evaluation["state_delta"].operations
    )
    start = phase(request, loader, HERO, "turn_start", 1, flow_owner="sm")
    after = start.candidate_state
    assert start.evaluation["status"] == "accepted", start.evaluation["error"]
    assert after is not None
    assert after.effect_states == after.combat_state.effect_lifecycles == ()
    assert not next(a for a in after.character_states if a.entity_id == FOE).conditions
    [expired] = [e for e in start.evaluation["proposed_events"] if isinstance(e, EffectExpired)]
    assert expired.effect_instance_id == effect.effect_instance_id
    [removal] = [
        op
        for op in start.evaluation["state_delta"].operations
        if isinstance(op, EffectLifecycleUpdate)
    ]
    assert (removal.identity, removal.expected_effect, removal.expected_lifecycle) == (
        effect_identity(effect),
        effect,
        clock,
    )


def test_sm_repeat_saves_read_current_passive_bless_against_the_ordered_candidate():
    request, paired_loader = paired_case(poison_first=True, seed=5)
    snapshot = request.state_snapshot
    target = request.actor_id
    spell = get_default_ruleset().get_spell("bless")
    loader = MemoryAssetLoader(
        items=[paired_loader.get_item(slug) for slug in paired_loader.list_slugs("items")],
        spells=[
            spell,
            *(paired_loader.get_spell(slug) for slug in paired_loader.list_slugs("spells")),
        ],
        features=[paired_loader.get_feature(slug) for slug in paired_loader.list_slugs("features")],
        conditions=[
            paired_loader.get_condition(slug) for slug in paired_loader.list_slugs("conditions")
        ],
    )
    blessing = effect_state(
        passive_effect_to_active_effect(
            spell.passive_effects[0],
            target_id=target,
            caster_id=FOE,
            concentration=True,
        )
    )
    snapshot = snapshot.model_copy(update={"effect_states": (*snapshot.effect_states, blessing)})
    request = request.model_copy(
        update={"state_snapshot": snapshot, "ruleset_binding": ruleset_binding(loader)}
    )
    end = phase(
        request, loader, target, "turn_end", snapshot.combat_state.turn_serial, flow_owner="sm"
    )
    assert end.evaluation["status"] == "accepted", end.evaluation["error"]
    saves = [ev for ev in end.evaluation["proposed_events"] if isinstance(ev, SaveRolled)]
    assert [save.ability for save in saves] == ["con", "wis"]
    rng = request.rng_context.state.restore()
    for save in saves:
        assert save.natural == rng.randint(1, 20)
        assert save.roll_total == save.natural + rng.randint(1, 4)
    assert end.evaluation["rng_transition"].next_state == RNGState.capture(rng)
    assert end.candidate_state.effect_states[-1] == blessing


def test_sm_repeat_saves_attribute_two_instances_of_the_same_application():
    request, _, _, loader = effect_case(seed=0, dc=30)
    snapshot = request.state_snapshot
    state = snapshot.combat_state
    [effect] = snapshot.effect_states
    [clock] = state.effect_lifecycles
    [link] = state.conditions_by_effect
    instance_ids = ("opaque-second", "opaque-first")
    effects = tuple(effect.model_copy(update={"effect_instance_id": id_}) for id_ in instance_ids)
    clocks = tuple(
        application_clock(e, clock.state.applied_turn_serial, clock.state.applied_round)
        for e in effects
    )
    snapshot = snapshot.model_copy(
        update={
            "effect_states": effects,
            "combat_state": state.model_copy(
                update={
                    "effect_lifecycles": clocks,
                    "conditions_by_effect": tuple(
                        link.model_copy(update={"identity": c.identity}) for c in clocks
                    ),
                }
            ),
        }
    )
    result = phase(
        request,
        loader,
        request.actor_id,
        "turn_end",
        state.turn_serial,
        snapshot=snapshot,
        flow_owner="sm",
        effect_instance_ids={},
    )
    assert result.evaluation["status"] == "accepted", result.evaluation["error"]
    saves = [e for e in result.evaluation["proposed_events"] if isinstance(e, SaveRolled)]
    assert tuple(save.effect_instance_id for save in saves) == instance_ids
    rng = request.rng_context.state.restore()
    for save, id_ in zip(saves, instance_ids, strict=True):
        assert (save.ability, save.dc, save.succeeded) == ("con", 30, False)
        assert save.roll_detail.d20.faces == [rng.randint(1, 20)]
        assert SaveRolled.model_validate_json(save.model_dump_json()).effect_instance_id == id_
    assert result.evaluation["rng_transition"].next_state == RNGState.capture(rng)
    assert result.candidate_state.effect_states == effects


@pytest.mark.parametrize("poison_first", [False, True])
def test_sm_repeat_saves_bind_legacy_ids_without_changing_candidate_or_rng(poison_first):
    request, loader = paired_case(poison_first=poison_first, seed=5)
    snapshot = request.state_snapshot
    target = request.actor_id
    serial = snapshot.combat_state.turn_serial
    keys = [effect_identity(e) for e in snapshot.effect_states if e.target_id == target]
    assert len(keys) == 2
    assert all(len(key) == 3 for key in keys)
    first_id, second_id = (
        ("poison-occurrence", "hold-occurrence")
        if poison_first
        else ("hold-occurrence", "poison-occurrence")
    )
    ids = dict(zip(keys, (first_id, second_id), strict=True))
    original = phase(request, loader, target, "turn_end", serial, flow_owner="sm")
    attributed = phase(
        request, loader, target, "turn_end", serial, flow_owner="sm", effect_instance_ids=ids
    )
    assert original.evaluation["status"] == attributed.evaluation["status"] == "accepted"
    assert attributed.candidate_state == original.candidate_state
    assert attributed.evaluation["state_delta"] == original.evaluation["state_delta"]
    assert attributed.evaluation["rng_transition"] == original.evaluation["rng_transition"]
    original_saves = [
        e for e in original.evaluation["proposed_events"] if isinstance(e, SaveRolled)
    ]
    entries = [
        event
        for event in attributed.evaluation["proposed_events"]
        if isinstance(event, (SaveRolled, EffectExpired, ConditionRemoved))
    ]
    first_save, expiry, removal, second_save = entries
    assert isinstance(first_save, SaveRolled)
    assert isinstance(second_save, SaveRolled)
    assert isinstance(expiry, EffectExpired)
    assert expiry.identity == keys[0]
    assert expiry.reason == "save_succeeded"
    assert isinstance(removal, ConditionRemoved)
    assert (removal.target_id, removal.condition) == (
        target,
        "poisoned" if poison_first else "paralyzed",
    )
    saves = [first_save, second_save]
    assert [e.effect_instance_id for e in saves] == [first_id, second_id]
    assert [e.natural for e in saves] == [20, 9]
    assert [e.succeeded for e in saves] == [True, False]
    assert [e.model_dump(exclude={"effect_instance_id"}) for e in saves] == [
        e.model_dump() for e in original_saves
    ]

    for invalid in (
        {},
        {keys[0]: first_id},
        dict.fromkeys(keys, "same-occurrence"),
        {**ids, (target, "other-effect", "other-source"): "unknown-occurrence"},
        {**ids, keys[0]: ""},
    ):
        refused = phase(
            request,
            loader,
            target,
            "turn_end",
            serial,
            flow_owner="sm",
            effect_instance_ids=invalid,
        )
        assert refused.evaluation["status"] == "unsupported"
        assert refused.candidate_state is None
        assert refused.evaluation["state_delta"] is refused.evaluation["rng_transition"] is None
        assert refused.evaluation["proposed_events"] == ()


def test_sm_start_projects_movement_from_effect_with_armor_class_floor():
    request, _, _ = turn_case()
    loader = get_default_ruleset()
    snapshot = request.state_snapshot
    plan = plan_region_effect_transition(
        scene_id=snapshot.scene_state.scene_id,
        source_id="mixed-field",
        target_id=HERO,
        ruleset_binding=loader.binding,
        loader=loader,
        entering=True,
        present=False,
        condition_immunities=(),
        rule=PassiveEffect.model_validate(
            dict(
                _id="mixed-field",
                name="Mixed Field",
                transfer=False,
                changes=[
                    {"key": "system.attributes.movement.walk", "mode": 2, "value": "10"},
                    {"key": "system.attributes.ac.min", "mode": 4, "value": "16"},
                ],
            )
        ),
    )
    assert plan.effect is not None
    snapshot = snapshot.model_copy(update={"effect_states": (plan.effect,)})
    request = request.model_copy(
        update={"state_snapshot": snapshot, "ruleset_binding": loader.binding}
    )
    start = phase(request, loader, HERO, "turn_start", None, opening=True, flow_owner="sm")
    after = adopt(snapshot, start)
    hero = next(a for a in after.character_states if a.entity_id == HERO)
    assert hero.movement_remaining == hero.base_speed + 10
    assert after.effect_states == snapshot.effect_states


def test_sm_idle_boundary_uses_linear_identity_and_lifecycle_reads(monkeypatch, record_property):
    request, loader, effect, _ = bound_sunbeam_case()
    snapshot = request.state_snapshot
    state = snapshot.combat_state
    compares = clock_reads = target_reads = 0
    original_eq = EffectState.__eq__
    original_getattribute = LifecycleRecord.__getattribute__
    original_effect_getattribute = EffectState.__getattribute__

    def compare(left, right):
        nonlocal compares
        compares += 1
        return original_eq(left, right)

    def read(record, name):
        nonlocal clock_reads
        if name == "identity":
            clock_reads += 1
        return original_getattribute(record, name)

    def read_effect(entry, name):
        nonlocal target_reads
        if name == "target_id":
            target_reads += 1
        return original_effect_getattribute(entry, name)

    monkeypatch.setattr(EffectState, "__eq__", compare)
    monkeypatch.setattr(EffectState, "__getattribute__", read_effect)
    monkeypatch.setattr(LifecycleRecord, "__getattribute__", read)

    def measure(count):
        nonlocal compares, clock_reads, target_reads
        effects = tuple(
            effect.model_copy(update={"effect_instance_id": f"test:idle-sunbeam-{i}"})
            for i in range(count)
        )
        clocks = tuple(application_clock(entry, 1, 1) for entry in effects)
        links = tuple(
            ConditionLink(identity=clock.identity, statuses=["blinded"]) for clock in clocks
        )
        spare_ids = tuple(f"character.unrelated_{i}" for i in range(count))
        spare = next(actor for actor in snapshot.character_states if actor.entity_id == HERO)
        outgoing = snapshot.model_copy(
            update={
                "effect_states": effects,
                "character_states": (
                    *snapshot.character_states,
                    *(spare.model_copy(update={"entity_id": identity}) for identity in spare_ids),
                ),
                "scene_state": snapshot.scene_state.model_copy(
                    update={
                        "grid": snapshot.scene_state.grid.model_copy(update={"width": count + 10}),
                    }
                ),
                "combat_state": state.model_copy(
                    update={
                        "current_turn_index": state.initiative_ids.index(FOE),
                        "turn_serial": 1,
                        "last_ended_turn": None,
                        "effect_lifecycles": clocks,
                        "conditions_by_effect": links,
                        "initiative_ids": (*state.initiative_ids, *spare_ids),
                        "party_ids": state.party_ids.union(spare_ids),
                        "actor_zone": {
                            **state.actor_zone,
                            **{identity: f"{i + 3},0" for i, identity in enumerate(spare_ids)},
                        },
                        "movement_ledgers": {
                            **state.movement_ledgers,
                            **{identity: state.movement_ledgers[HERO] for identity in spare_ids},
                        },
                    }
                ),
            }
        )
        compares = clock_reads = target_reads = 0
        result = phase(request, loader, FOE, "turn_end", 1, snapshot=outgoing, flow_owner="sm")
        evidence = compares, clock_reads, target_reads
        assert result.evaluation["status"] == "accepted", result.evaluation["error"]
        assert not any(
            isinstance(op, EffectLifecycleUpdate)
            for op in result.evaluation["state_delta"].operations
        )
        assert result.candidate_state.effect_states == effects
        return evidence

    small = measure(4)
    large = measure(32)
    record_property("effect_comparisons_lifecycle_reads_target_reads_at_4", small)
    record_property("effect_comparisons_lifecycle_reads_target_reads_at_32", large)
    assert all(after <= 8 * before + 8 for before, after in zip(small, large, strict=True)), (
        small,
        large,
    )


def test_sm_checks_converted_clock_only_on_its_bound_unconsumed_phase(monkeypatch):
    loader = _duration_ruleset("source", "turn_end")
    request = cast_request()
    snapshot, clock = with_longstrider(request.state_snapshot, loader, source=HERO, seconds=12)
    request = request.model_copy(
        update={"state_snapshot": snapshot, "ruleset_binding": loader.binding}
    )
    validations = []
    original = ActualPhaseComputation._validate_converted

    def validate(computation, effect, identity):
        validations.append(identity)
        return original(computation, effect, identity)

    monkeypatch.setattr(ActualPhaseComputation, "_validate_converted", validate)
    start = phase(request, loader, HERO, "turn_start", None, opening=True, flow_owner="sm")
    started = adopt(snapshot, start)
    assert not validations
    assert started.duration_clocks == (clock,)

    end = phase(request, loader, HERO, "turn_end", 1, snapshot=started, flow_owner="sm")
    ended = adopt(started, end)
    assert validations == [clock.identity]
    [remaining] = ended.duration_clocks
    assert remaining.remaining_rounds == 1
    assert remaining.last_consumed_turn_serial == 1

    repeat_input = started.model_copy(update={"duration_clocks": (remaining,)})
    duplicate = phase(request, loader, HERO, "turn_end", 1, snapshot=repeat_input, flow_owner="sm")
    assert adopt(repeat_input, duplicate).duration_clocks == (remaining,)
    assert validations == [clock.identity]

    forged = started.model_copy(
        update={
            "duration_clocks": (
                clock.model_copy(update={"anchor_actor_id": FOE, "phase": "turn_start"}),
            )
        }
    )
    result = phase(request, loader, HERO, "turn_end", 1, snapshot=forged, flow_owner="sm")
    assert result.evaluation["status"] == "unsupported"
    assert "bound elapsed duration or boundary" in result.evaluation["error"].reason
    assert result.evaluation["state_delta"] is result.evaluation["rng_transition"] is None
    assert result.evaluation["proposed_events"] == ()


def test_sm_idle_phase_carries_consumed_one_use_grant_and_rejects_forged_clock():
    request, _, _ = turn_case()
    loader = get_default_ruleset()
    feature = loader.get_feature("improved-brutal-strike")
    option = feature.attack_rider_options["staggering-blow"]
    [binding] = option.effects
    template = next(item for item in feature.passive_effects if item.id == binding.effect_id)
    active = passive_effect_to_active_effect(template, target_id=FOE, caster_id=HERO)
    active = active.model_copy(
        update={
            "id": f"effect:rider:{feature.slug}:{binding.effect_id}",
            "origin": f"rider:{feature.slug}:{option.activity_id}:{HERO}",
            "changes": [
                change for change in active.changes if change.key != "flags.save.next_disadvantage"
            ],
        }
    )
    effect = effect_state(
        bind_effect_lifecycle(
            active,
            binding.lifecycle,
            source_id=HERO,
            source_kind="feature",
            source_slug=feature.slug,
            activity_id=option.activity_id,
        )
    )
    registered = application_clock(effect, 1, 1)
    consumed = registered.model_copy(
        update={
            "state": replace(registered.state, remaining_one_use_modifiers=()),
        }
    )
    snapshot = request.state_snapshot
    state = snapshot.combat_state.model_copy(
        update={
            "current_turn_index": snapshot.combat_state.initiative_ids.index(FOE),
            "effect_lifecycles": (consumed,),
            "conditions_by_effect": (ConditionLink(identity=consumed.identity, statuses=[]),),
        }
    )
    snapshot = snapshot.model_copy(update={"effect_states": (effect,), "combat_state": state})
    request = request.model_copy(
        update={"state_snapshot": snapshot, "ruleset_binding": loader.binding}
    )

    result = phase(request, loader, FOE, "turn_end", 1, flow_owner="sm")
    assert result.evaluation["status"] == "accepted", result.evaluation["error"]
    assert result.candidate_state.effect_states == (effect,)
    assert result.candidate_state.combat_state.effect_lifecycles == (consumed,)
    assert not result.evaluation["rng_transition"].state_changed

    for mutations in (
        {"remaining_one_use_modifiers": ("next_attack_bonus_other_creature",)},
        {"remaining_one_use_modifiers": ("next_save_disadvantage", "next_save_disadvantage")},
        {"expiry_actor_id": FOE},
    ):
        forged = consumed.model_copy(update={"state": replace(consumed.state, **mutations)})
        fixed = snapshot.model_copy(
            update={
                "combat_state": state.model_copy(update={"effect_lifecycles": (forged,)}),
            }
        )
        refusal = phase(request, loader, FOE, "turn_end", 1, snapshot=fixed, flow_owner="sm")
        assert refusal.evaluation["status"] == "unsupported"
        assert "contradicts its application" in refusal.evaluation["error"].reason
        assert refusal.evaluation["state_delta"] is refusal.evaluation["rng_transition"] is None
        assert refusal.evaluation["proposed_events"] == ()


def test_sm_target_repeat_save_uses_application_facts_after_source_leaves():
    request, _, _, loader = effect_case(seed=5, dc=30)
    snapshot = request.state_snapshot
    [original_effect] = snapshot.effect_states
    [original_clock] = snapshot.combat_state.effect_lifecycles
    app = original_effect.lifecycle
    absent_source = "character.departed_rogue"
    assert absent_source not in snapshot.combat_state.initiative_ids
    assert original_effect.origin.endswith(app.source_id)
    effect = original_effect.model_copy(
        update={
            "origin": original_effect.origin.removesuffix(app.source_id) + absent_source,
            "lifecycle": app.model_copy(update={"source_id": absent_source}),
        }
    )
    clock = application_clock(
        effect, original_clock.state.applied_turn_serial, original_clock.state.applied_round
    )
    state = snapshot.combat_state.model_copy(
        update={
            "effect_lifecycles": (clock,),
            "conditions_by_effect": (
                ConditionLink(identity=clock.identity, statuses=["poisoned"]),
            ),
        }
    )
    detached = snapshot.model_copy(update={"effect_states": (effect,), "combat_state": state})
    target = request.actor_id

    reference = phase(request, loader, target, "turn_end", state.turn_serial, flow_owner="sm")
    assert reference.evaluation["status"] == "accepted", reference.evaluation["error"]
    result = phase(
        request,
        loader,
        target,
        "turn_end",
        state.turn_serial,
        snapshot=detached,
        flow_owner="sm",
    )
    assert result.evaluation["status"] == "accepted", result.evaluation["error"]
    [save] = [e for e in result.evaluation["proposed_events"] if isinstance(e, SaveRolled)]
    assert save == next(
        e for e in reference.evaluation["proposed_events"] if isinstance(e, SaveRolled)
    )
    assert result.evaluation["rng_transition"] == reference.evaluation["rng_transition"]
    [update] = [
        op
        for op in result.evaluation["state_delta"].operations
        if isinstance(op, EffectLifecycleUpdate)
    ]
    assert update.expected_lifecycle == clock
    assert update.lifecycle.state.last_repeat_turn_serial == state.turn_serial
    assert update.effect == effect
