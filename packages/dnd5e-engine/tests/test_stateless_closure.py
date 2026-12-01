"""Terminal closure, independent commit consumption and Legacy outcome parity."""

import asyncio
from copy import deepcopy

import pytest
from pydantic import ValidationError
from pydantic_core import to_json

from dnd5e_engine import evaluation_closure, outcome_rules
from dnd5e_engine import evaluation_delta as delta
from dnd5e_engine import orchestrator as orch
from dnd5e_engine.evaluation_contracts import (
    CombatClosePayload,
    ConfiguredCloseFact,
    RuleEvaluationRequest,
    RuleEvaluationResult,
)
from dnd5e_engine.evaluation_rng import RNGState
from dnd5e_engine.evaluation_ruleset import RulesetBindingError
from dnd5e_engine.evaluation_snapshot import capture_combat_snapshot
from dnd5e_engine.evaluation_state import CombatSnapshot, ConditionRecord, InventoryState
from dnd5e_engine.evaluation_turn import evaluate_closing_turn
from dnd5e_engine.events import (
    CombatEnded,
    EffectExpired,
    RoundEnded,
    SaveRolled,
    TurnEnded,
    TurnPhase,
)
from dnd5e_engine.outcome import DeathRecord, LootDrop
from dnd5e_engine.specs import GridScene
from tests.evaluation_support import FOE, HERO, synthetic_loader
from tests.test_stateless_attack import execute, request_and_live


def terminal_request(*, defeat=False):
    request, handle, live = request_and_live(ac=1, hp=1)
    live.xp_value_by_entity[FOE] = 50
    if defeat:
        live.initiative[0] = live.initiative[0].model_copy(
            update={"hp_current": 0, "is_alive": False}
        )
        live.tracked_hp[HERO] = 0
        live.dead_ids.add(HERO)
        live.deaths_recorded.append(
            DeathRecord(
                target_id=HERO,
                target_kind="character",
                location_id=live.scene_location_id,
                reason="instant_kill",
                killer_id=FOE,
            )
        )
    else:
        asyncio.run(orch.submit_player_intent(handle, HERO, request.payload))
    snapshot = capture_combat_snapshot(
        live,
        resource_state=None,
        casting_state=None,
        inventory_state=InventoryState(entries=()),
        grid=GridScene(width=3, height=3),
        world_version=7,
        combat_id="combat:synthetic",
    )
    return (
        request.model_copy(
            update={
                "schema_version": "engine-evaluation/24",
                "operation_kind": "combat.close",
                "payload": CombatClosePayload(kind="combat.close"),
                "state_snapshot": snapshot,
            }
        ),
        handle,
        live,
    )


def consume(snapshot, result, *, xp=10, fail=False):
    """Host-style atomic candidate; all owner/expected checks precede publication."""
    assert result.status == "accepted"
    assert result.state_delta.expected_world_version == snapshot.world_version
    candidate = snapshot.model_dump(mode="python")
    actors = {a["entity_id"]: a for a in candidate["character_states"]}
    state = candidate["combat_state"]
    for op in result.state_delta.operations:
        if isinstance(op, delta.DeathStateUpdate):
            actor = actors[op.target_id]
            assert {k: actor[k] for k in type(op.expected).model_fields} == op.expected.model_dump()
            actor.update(op.value.model_dump())
        elif isinstance(op, delta.TurnUpdate):
            assert {k: state[k] for k in type(op.expected).model_fields} == op.expected.model_dump()
            assert op.value == op.expected.model_copy(
                update={
                    "last_ended_turn": (
                        state["round_number"],
                        state["initiative_ids"][state["current_turn_index"]],
                    )
                }
            )
            state.update(op.value.model_dump())
        elif isinstance(op, delta.CombatClose):
            assert state["combat_id"] == op.combat_id
            assert state["ended"] is op.expected_ended
            assert op.historical.residual_hp == {
                i: actors[i]["hp_current"] for i in state["party_ids"]
            }
            assert {r.target_id for r in op.historical.deaths} == state["dead_ids"]
            assert set(op.xp_increments) <= state["party_ids"] - state["dead_ids"]
            assert op.historical.expended_resources == state["expended_resources"]
            state["ended"] = op.ended
            xp += op.xp_increments.get(HERO, 0)
        else:
            raise TypeError(f"unexpected closure operation {op.kind}")
    result.rng_transition.verify_input(result_to_rng_context(result))
    if fail:
        raise RuntimeError("host commit fault")
    return CombatSnapshot.model_validate_json(to_json(candidate)), xp


def result_to_rng_context(result):
    from dnd5e_engine.evaluation_rng import RNGContext

    transition = result.rng_transition
    return RNGContext(
        stream_id=transition.stream_id,
        version=transition.input_version,
        state=transition.input_state,
    )


@pytest.mark.parametrize("defeat", [False, True])
def test_terminal_closure_legacy_outcome_and_atomic_consumer(monkeypatch, defeat):
    request, handle, _live = terminal_request(defeat=defeat)
    before = deepcopy(request)
    legacy = asyncio.run(orch.end_combat(handle))
    monkeypatch.setattr(orch, "_get_live", lambda *a: pytest.fail("registry access"))
    monkeypatch.setattr(orch, "CombatHandle", lambda *a: pytest.fail("legacy handle"))
    result = execute(request)
    assert result == execute(request)
    assert request == before
    assert result.status == "accepted"
    closure = result.state_delta.operations[-1]
    assert isinstance(closure, delta.CombatClose)
    assert closure.reason == legacy.outcome.ended_reason
    assert closure.xp_increments == legacy.outcome.xp_awarded
    for field in ("residual_hp", "residual_temp_hp", "expended_resources"):
        assert getattr(closure.historical, field) == getattr(legacy.outcome, field)
    assert [r.model_dump() for r in closure.historical.deaths] == [
        r.model_dump() for r in legacy.outcome.deaths
    ]
    assert tuple(legacy.events) == (CombatEnded(reason=closure.reason),)
    state = request.state_snapshot.combat_state
    prefix = (
        ()
        if defeat
        else (
            TurnPhase(actor_id=HERO, phase="turn_end", round_number=state.round_number),
            TurnEnded(actor_id=HERO),
        )
    )
    assert result.proposed_events == (
        *prefix,
        RoundEnded(round_number=state.round_number),
        *legacy.events,
    )
    assert not result.rng_transition.state_changed
    assert result.rng_transition.next_state == request.rng_context.state
    committed, xp = consume(request.state_snapshot, result)
    assert committed.combat_state.ended
    assert all(
        not a.is_alive
        for a in committed.character_states
        if a.entity_id in committed.combat_state.dead_ids
    )
    assert xp == (10 if defeat else 60)
    assert (
        execute(request.model_copy(update={"state_snapshot": committed})).error.code
        == "combat_ended"
    )
    with pytest.raises(AssertionError):
        consume(committed, result, xp=xp)
    with pytest.raises(RuntimeError, match="host commit fault"):
        consume(request.state_snapshot, result, fail=True)
    assert request == before
    assert RuleEvaluationResult.model_validate_json(result.model_dump_json()) == result


def test_closure_ends_current_round_before_living_opponent_gets_a_turn():
    """An early defeat closes the already started round without advancing initiative."""
    request, _, _ = terminal_request(defeat=True)
    wire = request.model_dump(mode="json")
    state = wire["state_snapshot"]["combat_state"]
    state.update(current_turn_index=0, round_number=7, turn_serial=13)
    assert state["initiative_ids"] == [HERO, FOE]
    assert FOE not in state["dead_ids"]

    request = RuleEvaluationRequest.model_validate_json(to_json(wire))
    result = execute(request)

    assert result.status == "accepted", result.error
    assert result.proposed_events == (
        RoundEnded(round_number=7),
        CombatEnded(reason="defeat_tpk"),
    )
    (closure,) = result.state_delta.operations
    assert isinstance(closure, delta.CombatClose)
    committed, _ = consume(request.state_snapshot, result)
    assert committed.combat_state.ended
    assert committed.combat_state.round_number == 7
    assert committed.combat_state.turn_serial == 13
    assert committed.combat_state.current_turn_index == 0
    assert not result.rng_transition.state_changed


def test_closing_turn_settles_current_actor_and_cannot_repeat(monkeypatch):
    """The internal phase shared with Pass advances no initiative and consumes no RNG."""
    request, _, _ = request_and_live()
    before = deepcopy(request)
    state = request.state_snapshot.combat_state
    current_actor = state.initiative_ids[state.current_turn_index]

    def settle(snapshot):
        return evaluate_closing_turn(
            snapshot,
            schema_version=request.schema_version,
            rng_context=request.rng_context,
            loader=synthetic_loader(),
        )

    settled = settle(request.state_snapshot)
    assert settled.evaluation["status"] == "accepted", settled.evaluation["error"]
    assert settled.evaluation["proposed_events"] == (
        TurnPhase(actor_id=current_actor, phase="turn_end", round_number=state.round_number),
        TurnEnded(actor_id=current_actor),
    )
    (turn,) = settled.evaluation["state_delta"].operations
    assert isinstance(turn, delta.TurnUpdate)
    assert turn.value == turn.expected.model_copy(
        update={"last_ended_turn": (state.round_number, current_actor)}
    )
    assert not settled.evaluation["rng_transition"].state_changed
    assert request == before

    monkeypatch.setattr(RNGState, "restore", lambda self: pytest.fail("settled turn drew RNG"))
    again = settle(settled.candidate_state)
    assert again.evaluation["status"] == "accepted"
    assert again.evaluation["state_delta"].operations == ()
    assert again.evaluation["proposed_events"] == ()
    assert again.candidate_state == settled.candidate_state
    assert not again.evaluation["rng_transition"].state_changed


def test_closing_turn_consumes_only_its_own_bound_turn_end():
    """Use the true closing boundary to settle an elapsed effect before the outcome."""
    from tests.test_stateless_elapsed_duration_clock import _duration_ruleset, with_longstrider
    from tests.test_stateless_spell_speed_effect import cast_request

    request = cast_request()
    ruleset = _duration_ruleset("source", "turn_end")
    snapshot = request.state_snapshot
    state = snapshot.combat_state
    actor_id = state.initiative_ids[state.current_turn_index]
    assert actor_id == HERO
    snapshot, matching = with_longstrider(snapshot, ruleset, source=HERO, target=HERO)
    snapshot, later = with_longstrider(snapshot, ruleset, source=FOE, target=HERO)

    settled = evaluate_closing_turn(
        snapshot,
        schema_version=request.schema_version,
        rng_context=request.rng_context,
        loader=ruleset,
    )

    assert settled.evaluation["status"] == "accepted", settled.evaluation["error"]
    phase, expired, end = settled.evaluation["proposed_events"]
    assert phase == TurnPhase(actor_id=HERO, phase="turn_end", round_number=state.round_number)
    assert isinstance(expired, EffectExpired)
    assert expired.identity == matching.identity
    assert end == TurnEnded(actor_id=HERO)
    (clock_update,) = [
        operation
        for operation in settled.evaluation["state_delta"].operations
        if isinstance(operation, delta.CombatDurationClockUpdate)
    ]
    assert clock_update.expected == matching
    assert clock_update.value is None
    assert settled.candidate_state.duration_clocks == (later,)
    assert settled.candidate_state.combat_state == state.model_copy(
        update={"last_ended_turn": (state.round_number, HERO)}
    )


def test_closing_turn_uses_the_ordered_end_saves_and_returns_their_rng():
    """The same TurnEnd resolver supplies the candidate for a configured close decision."""
    from tests.test_stateless_hold_poison_turn import paired_case

    request, loader = paired_case(poison_first=True)
    snapshot = request.state_snapshot
    state = snapshot.combat_state
    settled = evaluate_closing_turn(
        snapshot,
        schema_version=request.schema_version,
        rng_context=request.rng_context,
        loader=loader,
    )

    assert settled.evaluation["status"] == "accepted", settled.evaluation["error"]
    events = settled.evaluation["proposed_events"]
    assert events[0] == TurnPhase(
        actor_id=request.actor_id, phase="turn_end", round_number=state.round_number
    )
    assert [event.ability for event in events if isinstance(event, SaveRolled)] == ["con", "wis"]
    assert events[-1] == TurnEnded(actor_id=request.actor_id)
    assert [
        op.identity
        for op in settled.evaluation["state_delta"].operations
        if isinstance(op, delta.EffectLifecycleUpdate)
    ] == [(effect.target_id, effect.id, effect.origin) for effect in snapshot.effect_states]
    assert settled.evaluation["rng_transition"].state_changed
    settled.evaluation["rng_transition"].verify_input(request.rng_context)
    after = settled.candidate_state.combat_state
    assert after.current_turn_index == state.current_turn_index
    assert after.round_number == state.round_number
    assert after.turn_serial == state.turn_serial
    assert after.last_ended_turn == (state.round_number, request.actor_id)


@pytest.mark.parametrize("settled", [False, True])
def test_public_configured_close_settles_only_live_current_duration_boundary(settled):
    from tests.test_stateless_elapsed_duration_clock import _duration_ruleset, with_longstrider
    from tests.test_stateless_spell_speed_effect import cast_request

    request = cast_request()
    ruleset = _duration_ruleset("source", "turn_end")
    snapshot, clock = with_longstrider(request.state_snapshot, ruleset, source=HERO, target=FOE)
    state = snapshot.combat_state
    assert state.initiative_ids[state.current_turn_index] == HERO
    if settled:
        # Recreate an already consumed, still active clock at that same boundary.
        snapshot, clock = with_longstrider(
            request.state_snapshot, ruleset, source=HERO, target=FOE, seconds=7
        )
        clock = clock.consume(actor_id=HERO, phase="turn_end", turn_serial=state.turn_serial)
        assert clock is not None
        snapshot = snapshot.model_copy(
            update={
                "duration_clocks": (clock,),
                "combat_state": state.model_copy(
                    update={"last_ended_turn": (state.round_number, HERO)}
                ),
            }
        )
    close_request = RuleEvaluationRequest.model_validate(
        request.model_copy(
            update={
                "actor_id": FOE,
                "operation_kind": "combat.close",
                "payload": CombatClosePayload(kind="combat.close"),
                "ruleset_binding": ruleset.binding,
                "state_snapshot": snapshot,
                "configured_close": ConfiguredCloseFact(
                    condition_id="test.switch",
                    combat_id=state.combat_id,
                    world_version=snapshot.world_version,
                    satisfied=True,
                ),
            }
        )
    )
    before = deepcopy(close_request)
    result = execute(close_request, ruleset)
    assert result.status == "accepted", result.error
    assert result == RuleEvaluationResult.model_validate_json(result.model_dump_json())
    assert result.proposed_events[-2:] == (
        RoundEnded(round_number=state.round_number),
        CombatEnded(reason="forced", condition_id="test.switch"),
    )
    closure = result.state_delta.operations[-1]
    assert isinstance(closure, delta.CombatClose)
    assert closure.historical.residual_hp == {
        actor.entity_id: actor.hp_current
        for actor in snapshot.character_states
        if actor.entity_id in state.party_ids
    }
    assert not result.rng_transition.state_changed
    assert close_request == before
    if settled:
        assert result.state_delta.operations == (closure,)
        assert len(result.proposed_events) == 2
        return
    assert result.proposed_events[:-2] == (
        TurnPhase(actor_id=HERO, phase="turn_end", round_number=state.round_number),
        EffectExpired(
            target_id=clock.identity[0],
            effect_id=clock.identity[1],
            origin=clock.identity[2],
            reason="duration",
            effect_instance_id=clock.identity[3],
        ),
        TurnEnded(actor_id=HERO),
    )
    (clock_update,) = [
        op
        for op in result.state_delta.operations
        if isinstance(op, delta.CombatDurationClockUpdate)
    ]
    assert clock_update.expected == clock
    assert clock_update.value is None
    (turn_update,) = [
        op for op in result.state_delta.operations if isinstance(op, delta.TurnUpdate)
    ]
    assert turn_update.value == turn_update.expected.model_copy(
        update={"last_ended_turn": (state.round_number, HERO)}
    )
    forged = close_request.model_copy(
        update={
            "state_snapshot": snapshot.model_copy(
                update={"duration_clocks": (clock.model_copy(update={"anchor_actor_id": FOE}),)}
            )
        }
    )
    refused = execute(forged, ruleset)
    assert refused.status == "unsupported"
    assert refused.error.code == "closure.capability"
    assert not refused.proposed_events
    assert refused.state_delta is None
    assert refused.rng_transition is None


def test_nonterminal_and_alien_actor_rejected_without_proposals():
    request, _, _ = request_and_live()
    request = request.model_copy(
        update={
            "schema_version": "engine-evaluation/24",
            "operation_kind": "combat.close",
            "payload": CombatClosePayload(kind="combat.close"),
        }
    )
    for candidate, code in [
        (request, "closure.nonterminal"),
        (request.model_copy(update={"actor_id": "missing"}), "actor_invalid"),
    ]:
        result = execute(candidate)
        assert result.status == "rejected"
        assert result.error.code == code
        assert result.state_delta is None
        assert result.rng_transition is None
        assert not result.proposed_events


def test_bound_world_passive_is_retained_by_direct_close():
    from dnd5e_engine.evaluation_ruleset import freeze_ruleset, get_default_ruleset
    from dnd5e_engine.evaluation_world_effect import (
        WorldEffectApplicationRequest,
        plan_longstrider_application,
    )
    from tests.test_spell_duration_overlay import project_overlay
    from tests.test_stateless_spell_speed_effect import cast_request

    request = cast_request()
    ruleset = freeze_ruleset(get_default_ruleset(), overlay=project_overlay())
    effect = plan_longstrider_application(
        WorldEffectApplicationRequest(
            schema_version="engine-world-effect/1",
            session_id=request.session_id,
            command_id="elapsed",
            source_id=HERO,
            target_id=FOE,
            ruleset_binding=ruleset.binding,
        ),
        loader=ruleset,
    ).effect
    assert effect.duration.until_long_rest
    snapshot = request.state_snapshot
    state = snapshot.combat_state
    actors = tuple(
        actor.model_copy(update={"movement_remaining": actor.movement_remaining + 10})
        if actor.entity_id == FOE
        else actor
        for actor in snapshot.character_states
    )
    request = RuleEvaluationRequest.model_validate(
        request.model_copy(
            update={
                "operation_kind": "combat.close",
                "payload": CombatClosePayload(kind="combat.close"),
                "ruleset_binding": ruleset.binding,
                "state_snapshot": snapshot.model_copy(
                    update={"effect_states": (effect,), "character_states": actors}
                ),
                "configured_close": ConfiguredCloseFact(
                    condition_id="test.switch",
                    combat_id=state.combat_id,
                    world_version=snapshot.world_version,
                    satisfied=True,
                ),
            }
        )
    )

    result = execute(request, ruleset)
    assert result.status == "accepted", result.error
    assert [type(op) for op in result.state_delta.operations] == [
        delta.TurnUpdate,
        delta.CombatClose,
    ]
    assert result.proposed_events == (
        TurnPhase(actor_id=HERO, phase="turn_end", round_number=state.round_number),
        TurnEnded(actor_id=HERO),
        RoundEnded(round_number=state.round_number),
        CombatEnded(reason="forced", condition_id="test.switch"),
    )


def test_verified_configured_closure_uses_forced_without_xp_and_terminal_precedes_it():
    with pytest.raises(ValidationError):
        CombatClosePayload.model_validate({"kind": "combat.close", "satisfied": True})
    request, _, _ = request_and_live()
    request = request.model_copy(
        update={
            "schema_version": "engine-evaluation/24",
            "operation_kind": "combat.close",
            "payload": CombatClosePayload(kind="combat.close"),
        }
    )
    fact = ConfiguredCloseFact(
        condition_id="test.switch",
        combat_id=request.state_snapshot.combat_state.combat_id,
        world_version=request.state_snapshot.world_version,
        satisfied=True,
    )
    configured = RuleEvaluationRequest.model_validate(
        request.model_copy(update={"configured_close": fact})
    )
    result = execute(configured)
    assert result.status == "accepted"
    turn, close = result.state_delta.operations
    assert isinstance(turn, delta.TurnUpdate)
    assert close.reason == "forced"
    assert close.condition_id == "test.switch"
    assert close.xp_increments == {}
    assert result.proposed_events == (
        TurnPhase(
            actor_id=HERO,
            phase="turn_end",
            round_number=request.state_snapshot.combat_state.round_number,
        ),
        TurnEnded(actor_id=HERO),
        RoundEnded(round_number=request.state_snapshot.combat_state.round_number),
        CombatEnded(reason="forced", condition_id="test.switch"),
    )
    assert consume(configured.state_snapshot, result)[1] == 10

    terminal, _, _ = terminal_request()
    terminal = RuleEvaluationRequest.model_validate(
        terminal.model_copy(
            update={
                "configured_close": fact.model_copy(
                    update={
                        "combat_id": terminal.state_snapshot.combat_state.combat_id,
                        "world_version": terminal.state_snapshot.world_version,
                    }
                )
            }
        )
    )
    victory = execute(terminal).state_delta.operations[-1]
    assert victory.reason == "victory"
    assert victory.condition_id is None
    assert victory.xp_increments


@pytest.mark.parametrize("stable", [False, True])
@pytest.mark.parametrize("foe_dead", [False, True])
def test_living_zero_hp_character_is_not_a_recorded_death(stable, foe_dead):
    """Closure uses committed death membership, not a living PC's zero HP."""
    request, _, _ = terminal_request() if foe_dead else request_and_live()
    wire = request.model_dump(mode="json")
    wire.update(schema_version="engine-evaluation/24", operation_kind="combat.close")
    wire["payload"] = {"kind": "combat.close"}
    snapshot = wire["state_snapshot"]
    hero = next(a for a in snapshot["character_states"] if a["entity_id"] == HERO)
    hero.update(
        hp_current=0,
        is_alive=True,
        death_saves={
            "successes": 3 if stable else 0,
            "failures": 0 if stable else 1,
            "is_stable": stable,
        },
        conditions=[
            ConditionRecord(
                condition="unconscious",
                source_entity_id="implied:event",
                scope="combat",
                duration_rounds=None,
                save_dc=None,
                applied_round=1,
                exhaustion_level=1,
                source_effect_id=None,
            ).model_dump(mode="json")
        ],
    )
    result = execute(RuleEvaluationRequest.model_validate_json(to_json(wire)))
    if foe_dead:
        assert result.status == "accepted", result.error
        close = result.state_delta.operations[-1]
        assert close.reason == "victory"
        assert close.historical.residual_hp[HERO] == 0
        assert close.xp_increments[HERO] > 0
    else:
        assert result.status == "rejected"
        assert result.error.code == "closure.nonterminal"
        assert result.state_delta is None


@pytest.mark.parametrize(
    "mutation",
    [None, "pouch", "source", "duration", "other_condition", "dying", "missing_record"],
)
def test_equipped_wizard_closure_with_recorded_death_save(monkeypatch, mutation):
    """The closure consumes complete equipment, condition and terminal death facts."""
    from tests.test_stateless_casting_v20 import canonical_healing_wire
    from tests.test_stateless_hold_cast import cast_case

    opening, _, _, loader = cast_case(pc=True)
    wire, _ = canonical_healing_wire(opening)
    wire.update(schema_version="engine-evaluation/30", operation_kind="combat.close")
    wire["payload"] = {"kind": "combat.close"}
    snapshot = wire["state_snapshot"]
    inventory = snapshot["inventory_state"]["entries"]
    for enemy in snapshot["character_states"]:
        if weapon := enemy["weapon_in_hands"]:
            weapon_id = f"weapon:{enemy['entity_id']}"
            enemy.update(held_weapon_instance_id=weapon_id, carried_item_slugs=[weapon])
            inventory.append(
                {
                    "instance_id": weapon_id,
                    "owner_id": enemy["entity_id"],
                    "item_slug": weapon,
                    "quantity": 1,
                    "charges_remaining_per_unit": 0,
                    "accessible": True,
                }
            )
    spells = snapshot["casting_state"]["actors"][0]["sources"][0]["spells"]
    next(spell for spell in spells if spell["spell_id"] == "hold-person")["material"] = {
        "inventory_instance_id": "pouch:wizard",
        "available": True,
    }
    wizard = next(a for a in snapshot["character_states"] if a["entity_id"] == FOE)
    wizard.update(hp_current=0, is_alive=False)
    wizard["death_saves"] = {"successes": 0, "failures": 3, "is_stable": False}
    condition = ConditionRecord(
        condition="unconscious",
        source_entity_id="implied:event",
        scope="combat",
        duration_rounds=None,
        save_dc=None,
        applied_round=1,
        exhaustion_level=1,
        source_effect_id=None,
    ).model_dump()
    wizard["conditions"] = [condition]
    state = snapshot["combat_state"]
    state["dead_ids"] = [FOE]
    state["deaths_recorded"] = [
        {
            "target_id": FOE,
            "target_kind": "character",
            "location_id": snapshot["scene_state"]["scene_id"],
            "reason": "death_saves",
            "killer_id": None,
        }
    ]
    if mutation == "pouch":
        inventory[0]["accessible"] = False
    elif mutation == "source":
        condition["source_entity_id"] = "implied:revive"
    elif mutation == "duration":
        condition["duration_rounds"] = 1
    elif mutation == "other_condition":
        condition["condition"] = "prone"
    elif mutation == "dying":
        state["dead_ids"] = []
        state["deaths_recorded"] = []
        wizard["is_alive"] = True
        wizard["death_saves"]["failures"] = 2
    elif mutation == "missing_record":
        state["deaths_recorded"] = []

    request = RuleEvaluationRequest.model_validate_json(to_json(wire))
    before = deepcopy(request)
    if mutation != "dying":
        monkeypatch.setattr(RNGState, "restore", lambda self: pytest.fail("RNG restored"))
    result = execute(request, loader)
    assert request == before
    if mutation:
        assert result.status == ("rejected" if mutation == "dying" else "unsupported")
        assert result.error.code == (
            "closure.nonterminal" if mutation == "dying" else "closure.capability"
        )
        assert result.state_delta is None
        assert result.rng_transition is None
        assert not result.proposed_events
        return

    assert result.status == "accepted", result.error
    (closure,) = result.state_delta.operations
    assert isinstance(closure, delta.CombatClose)
    assert closure.reason == "defeat_tpk"
    assert [record.model_dump() for record in closure.historical.deaths] == [
        record.model_dump() for record in request.state_snapshot.combat_state.deaths_recorded
    ]
    assert result.proposed_events == (
        RoundEnded(round_number=request.state_snapshot.combat_state.round_number),
        CombatEnded(reason="defeat_tpk"),
    )
    assert not result.rng_transition.state_changed


@pytest.mark.parametrize(
    "mutation",
    [
        "missing_record",
        "hp",
        "kind",
        "location",
        "killer",
        "alive_pc",
        "resources",
        "effects",
        "dying",
    ],
)
def test_inconsistent_or_unmigrated_closure_refused(monkeypatch, mutation):
    request, _, _ = terminal_request(defeat=mutation == "alive_pc")
    snapshot = request.state_snapshot
    state = snapshot.combat_state
    if mutation == "missing_record":
        state.deaths_recorded.clear()
    elif mutation in ("kind", "location", "killer"):
        field, value = {
            "kind": ("target_kind", "npc"),
            "location": ("location_id", "elsewhere"),
            "killer": ("killer_id", "missing"),
        }[mutation]
        state.deaths_recorded[0] = state.deaths_recorded[0].model_copy(update={field: value})
    elif mutation in ("hp", "alive_pc", "dying"):
        index, changes = {
            "hp": (1, {"hp_current": 1}),
            "alive_pc": (0, {"is_alive": True}),
            "dying": (0, {"hp_current": 0}),
        }[mutation]
        snapshot.character_states[index].__dict__.update(changes)
    elif mutation == "resources":
        state.expended_resources["missing"] = {"slot": 1}
    else:
        state.hidden_entities.add(HERO)
    monkeypatch.setattr(RNGState, "restore", lambda self: pytest.fail("RNG restored"))
    result = execute(request)
    assert result.status == "unsupported"
    assert result.state_delta is None
    assert result.rng_transition is None
    assert not result.proposed_events


def test_closure_versions_and_binding():
    request, _, _ = terminal_request()
    with pytest.raises(ValidationError):
        execute(request.model_copy(update={"schema_version": "engine-evaluation/1"}))
    with pytest.raises(ValidationError):
        execute(request.model_copy(update={"schema_version": "engine-evaluation/229"}))
    with pytest.raises(RulesetBindingError):
        execute(
            request.model_copy(
                update={
                    "ruleset_binding": request.ruleset_binding.model_copy(
                        update={"evaluator_version": "stale"}
                    )
                }
            )
        )
    result = execute(request)
    with pytest.raises(ValidationError):
        RuleEvaluationResult.model_validate(
            result.model_copy(update={"schema_version": "engine-evaluation/1"})
        )
    attack, _, _ = request_and_live()
    attack_result = execute(attack)
    with pytest.raises(ValueError, match="identity/version/binding"):
        attack_result.verify_request(
            attack.model_copy(update={"schema_version": "engine-evaluation/1"})
        )


def test_closure_fault_and_nonempty_loot_do_not_leak(monkeypatch):
    request, _, _ = terminal_request()
    before = deepcopy(request)
    from dnd5e_engine import evaluation_closure

    project = evaluation_closure.project_outcome

    def faulty(**facts):
        facts["actors"].clear()
        raise RuntimeError("projector fault")

    monkeypatch.setattr(evaluation_closure, "project_outcome", faulty)
    with pytest.raises(RuntimeError, match="projector fault"):
        execute(request)
    assert request == before

    def loot(**facts):
        outcome = project(**facts)
        outcome.loot_drops.append(LootDrop(source="transfer", item_id="item:test", to_id=HERO))
        return outcome

    monkeypatch.setattr(evaluation_closure, "project_outcome", loot)
    result = execute(request)
    assert result.status == "unsupported"
    assert result.error.code == "closure.loot"
    assert request == before


@pytest.mark.parametrize(
    "field", ["target_id", "target_kind", "location_id", "reason", "killer_id"]
)
def test_terminal_death_boundary_requires_every_field(field):
    request, _, _ = terminal_request()
    wire = request.model_dump(mode="python")
    del wire["state_snapshot"]["combat_state"]["deaths_recorded"][0][field]
    with pytest.raises(ValidationError):
        RuleEvaluationRequest.model_validate(wire)


def test_resources_and_zero_xp_are_informational_balances():
    request, _, _ = terminal_request()
    request.state_snapshot.combat_state.expended_resources[HERO] = {"1": 2}
    request.state_snapshot.combat_state.xp_value_by_entity[FOE] = 0
    result = execute(request)
    closure = result.state_delta.operations[-1]
    assert closure.xp_increments == {}
    assert closure.historical.expended_resources == {HERO: {"1": 2}}
    assert [type(op) for op in result.state_delta.operations] == [
        delta.TurnUpdate,
        delta.CombatClose,
    ]
    committed, xp = consume(request.state_snapshot, result)
    assert committed.combat_state.expended_resources == {HERO: {"1": 2}}
    assert xp == 10


@pytest.mark.parametrize(
    ("reason", "defeat"), [("victory", False), ("defeat_tpk", True), ("forced", False)]
)
@pytest.mark.parametrize("carry_elapsed_effect", [False, True])
def test_host_resolved_closure_projects_consequences_without_reclassifying(
    monkeypatch, reason, defeat, carry_elapsed_effect
):
    from dnd5e_engine.evaluation_ruleset import get_default_ruleset
    from dnd5e_engine.evaluation_world_effect import (
        WorldEffectApplicationRequest,
        plan_longstrider_application,
    )

    request, _, _ = terminal_request(defeat=defeat)
    loader = synthetic_loader()
    if carry_elapsed_effect:
        loader = get_default_ruleset()
        surviving_actor = FOE if defeat else HERO
        spell = plan_longstrider_application(
            WorldEffectApplicationRequest(
                schema_version="engine-world-effect/1",
                session_id=request.session_id,
                command_id="surviving-elapsed-longstrider",
                source_id=surviving_actor,
                target_id=surviving_actor,
                ruleset_binding=loader.binding,
            ),
            loader=loader,
        )
        request = RuleEvaluationRequest.model_validate(
            request.model_copy(
                update={
                    "ruleset_binding": loader.binding,
                    "state_snapshot": request.state_snapshot.model_copy(
                        update={"effect_states": (spell.effect,)}
                    ),
                }
            )
        )
    snapshot = request.state_snapshot
    state = snapshot.combat_state
    if reason == "forced":
        proof = ConfiguredCloseFact(
            condition_id="host:objective-met",
            combat_id=state.combat_id,
            world_version=snapshot.world_version,
            satisfied=True,
        )
        request = request.model_copy(update={"configured_close": proof})
    before = deepcopy(request)

    def forbidden(*args, **kwargs):
        pytest.fail("host-resolved closure attempted to classify or evaluate another TurnEnd")

    monkeypatch.setattr(evaluation_closure, "derive_ended_reason", forbidden)
    monkeypatch.setattr(outcome_rules, "derive_ended_reason", forbidden)
    monkeypatch.setattr(evaluation_closure, "evaluate_closing_turn", forbidden)
    result = evaluation_closure.evaluate_closure(request, loader, resolved_reason=reason)
    assert result["status"] == "accepted", result["error"]
    (close,) = result["state_delta"].operations
    assert type(close) is delta.CombatClose
    assert close.reason == reason
    assert close.condition_id == ("host:objective-met" if reason == "forced" else None)
    assert close.xp_increments == ({HERO: 50} if reason == "victory" else {})
    assert result["proposed_events"] == (
        CombatEnded(reason=reason, condition_id=close.condition_id),
    )
    assert result["rng_transition"].next_state == request.rng_context.state
    assert request == before


def test_host_resolved_closure_still_checks_authoritative_death_records(monkeypatch):
    request, _, _ = terminal_request()
    request.state_snapshot.combat_state.deaths_recorded.clear()
    monkeypatch.setattr(RNGState, "restore", lambda self: pytest.fail("RNG restored"))

    result = evaluation_closure.evaluate_closure(
        request, synthetic_loader(), resolved_reason="victory"
    )

    assert result["status"] == "unsupported"
    assert result["error"].code == "closure.death_state"
    assert result["state_delta"] is result["rng_transition"] is None
    assert not result["proposed_events"]


def test_host_forced_closure_requires_proof_of_this_fixed_snapshot():
    request, _, _ = terminal_request()
    loader = synthetic_loader()
    refused = evaluation_closure.evaluate_closure(request, loader, resolved_reason="forced")
    assert refused["status"] == "rejected"
    assert refused["state_delta"] is refused["rng_transition"] is None
    assert refused["proposed_events"] == ()

    snapshot = request.state_snapshot
    wrong = ConfiguredCloseFact(
        condition_id="host:objective-met",
        combat_id=snapshot.combat_state.combat_id,
        world_version=snapshot.world_version + 1,
        satisfied=True,
    )
    with pytest.raises(ValidationError, match="configured close must match"):
        evaluation_closure.evaluate_closure(
            request.model_copy(update={"configured_close": wrong}),
            loader,
            resolved_reason="forced",
        )
