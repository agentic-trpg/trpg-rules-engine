"""Bound Burning across the public stateless Pass and closure evaluators."""

from copy import deepcopy
from random import Random

import pytest
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader
from pydantic import ValidationError

from dnd5e_engine.activities.effects import passive_effect_to_active_effect
from dnd5e_engine.evaluation_burning import BURNING_EFFECT_ID, burning_turn_input
from dnd5e_engine.evaluation_contracts import (
    CombatClosePayload,
    CombatIntentPayload,
    RuleEvaluationResult,
)
from dnd5e_engine.evaluation_delta import CombatClose, EffectLifecycleUpdate
from dnd5e_engine.evaluation_effects import effect_state
from dnd5e_engine.evaluation_rng import RNGState
from dnd5e_engine.evaluation_ruleset import ruleset_binding
from dnd5e_engine.evaluation_turn import evaluate_turn_candidate, evaluate_turn_phase
from dnd5e_engine.events import DamageApplied, DeathSaveRolled, EffectExpired, TurnPhase
from tests.evaluation_support import FOE, HERO, WEAPON, synthetic_loader
from tests.test_stateless_attack import apply_delta, execute
from tests.test_stateless_haste import apply_haste, haste_case, step
from tests.test_stateless_turn import turn_case


def burning_case(*, hp=1, dying=False, target=HERO, source=FOE, hp_temp=0, seed=0):
    request, _, _ = turn_case(npc=target == HERO, dying=dying, seed=seed)
    item = BundledAssetLoader().get_item("alchemists-fire")
    loader = MemoryAssetLoader(items=[synthetic_loader().get_item(WEAPON), item])
    return with_burning(request, loader, source, target, hp, hp_temp), loader


def with_burning(request, loader, source, target, hp, hp_temp=0):
    snapshot = request.state_snapshot
    definition = loader.get_item("alchemists-fire").passive_effects[0]
    application = passive_effect_to_active_effect(definition, target_id=target, caster_id=source)
    burning = effect_state(
        application.model_copy(update={"origin": f"item:alchemists-fire:{source}"})
    )
    actors = tuple(
        actor.model_copy(update={"hp_current": hp, "temp_hp": hp_temp})
        if actor.entity_id == target
        else actor
        for actor in snapshot.character_states
    )
    return request.model_copy(
        update={
            "ruleset_binding": ruleset_binding(loader),
            "state_snapshot": snapshot.model_copy(
                update={
                    "character_states": actors,
                    "effect_states": (*snapshot.effect_states, burning),
                }
            ),
        }
    )


def phases(result):
    return [
        (e.phase, e.actor_id, e.round_number)
        for e in result.proposed_events
        if isinstance(e, TurnPhase)
    ]


def test_burning_knockout_skips_the_turn_after_ending_it_without_a_death_save():
    request, loader = burning_case()
    original = deepcopy(request)
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    assert result == execute(request, loader)
    assert request == original
    assert result == RuleEvaluationResult.model_validate_json(result.model_dump_json())
    assert phases(result) == [
        ("turn_end", FOE, 1),
        ("round_start", None, 2),
        ("turn_start", HERO, 2),
        ("turn_end", HERO, 2),
        ("turn_start", FOE, 2),
    ]
    assert not any(isinstance(e, DeathSaveRolled) for e in result.proposed_events)
    assert [e.type for e in result.proposed_events] == [
        "intent_submitted",
        "turn_phase",
        "turn_ended",
        "round_ended",
        "round_started",
        "turn_phase",
        "turn_started",
        "turn_phase",
        "damage_applied",
        "unconscious",
        "condition_applied",
        "turn_phase",
        "turn_ended",
        "turn_started",
        "turn_phase",
    ]
    [damage] = [e for e in result.proposed_events if isinstance(e, DamageApplied)]
    assert (damage.source_id, damage.source_actor_id, damage.damage_instance_id) == (
        "item:alchemists-fire",
        FOE,
        f"damage:1:{FOE}:{HERO}",
    )
    rng = Random(0)
    assert damage.amount == rng.randint(1, 4)
    assert result.rng_transition.next_state == RNGState.capture(rng)
    after = apply_delta(request.state_snapshot, result)
    hero = next(a for a in after.character_states if a.entity_id == HERO)
    assert hero.hp_current == hero.movement_remaining == 0
    assert hero.is_alive
    assert [c.condition for c in hero.conditions] == ["unconscious"]
    assert after.combat_state.turn_serial == request.state_snapshot.combat_state.turn_serial + 2
    assert after.combat_state.last_ended_turn == (2, HERO)
    assert after.effect_states == request.state_snapshot.effect_states


def test_temporary_hp_absorbs_fire_and_handoff_remains_with_the_entrant():
    request, loader = burning_case(hp_temp=4)
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    assert phases(result)[-1] == ("turn_start", HERO, 2)
    assert len(phases(result)) == 3
    after = apply_delta(request.state_snapshot, result)
    hero = next(a for a in after.character_states if a.entity_id == HERO)
    assert (hero.hp_current, hero.temp_hp, hero.conditions) == (1, 0, [])


@pytest.mark.parametrize("extra_burning", [False, True])
def test_turn_start_death_can_use_normal_terminal_closure_without_another_handoff(
    extra_burning,
):
    request, loader = burning_case(target=FOE, source=HERO)
    if extra_burning:
        request = with_burning(request, loader, FOE, HERO, hp=10)
        snapshot = request.state_snapshot
        request = request.model_copy(
            update={
                "state_snapshot": snapshot.model_copy(
                    update={
                        "effect_states": tuple(
                            effect.model_copy(
                                update={"effect_instance_id": f"burning-instance:{index}"}
                            )
                            for index, effect in enumerate(snapshot.effect_states)
                        )
                    }
                )
            }
        )
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    assert phases(result) == [("turn_end", HERO, 1), ("turn_start", FOE, 1)]
    after = apply_delta(request.state_snapshot, result)
    assert after.combat_state.dead_ids == {FOE}
    close = request.model_copy(
        update={
            "operation_kind": "combat.close",
            "payload": CombatClosePayload(kind="combat.close"),
            "state_snapshot": after,
            "rng_context": request.rng_context.model_copy(
                update={"state": result.rng_transition.next_state}
            ),
        }
    )
    terminal = execute(close, loader)
    assert terminal.status == "accepted", terminal.error
    [outcome] = [op for op in terminal.state_delta.operations if isinstance(op, CombatClose)]
    assert outcome.reason == "victory"
    assert [(d.target_id, d.killer_id) for d in outcome.historical.deaths] == [(FOE, HERO)]


def test_natural_twenty_restores_hp_before_burning_knocks_entrant_out_again():
    request, loader = burning_case(dying=True, hp=0, seed=5)
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    events = result.proposed_events
    [save] = [e for e in events if isinstance(e, DeathSaveRolled)]
    [damage] = [e for e in events if isinstance(e, DamageApplied)]
    assert save.roll_total == 20
    assert events.index(save) < events.index(damage)
    rng = Random(5)
    assert rng.randint(1, 20) == 20
    assert damage.amount == rng.randint(1, 4)
    assert result.rng_transition.next_state == RNGState.capture(rng)
    hero = next(
        a
        for a in apply_delta(request.state_snapshot, result).character_states
        if a.entity_id == HERO
    )
    assert hero.hp_current == 0
    assert hero.is_alive
    assert hero.death_saves is None or hero.death_saves.failures == 0
    assert phases(result)[-2:] == [("turn_end", HERO, 2), ("turn_start", FOE, 2)]


@pytest.mark.parametrize("mutation", ["bad_origin", "altered_effect"])
def test_burning_refuses_unverified_facts_without_results(mutation):
    request, loader = burning_case()
    snapshot = request.state_snapshot
    [effect] = snapshot.effect_states
    effects = {
        "bad_origin": (effect.model_copy(update={"origin": "environment"}),),
        "altered_effect": (effect.model_copy(update={"disabled": True}),),
    }[mutation]
    request = request.model_copy(
        update={"state_snapshot": snapshot.model_copy(update={"effect_states": effects})}
    )
    result = execute(request, loader)
    assert result.status == "unsupported", result.error
    assert result.error.code == "turn.burning"
    assert result.proposed_events == ()
    assert result.state_delta is result.rng_transition is None


def test_two_burning_targets_resolve_at_their_actual_starts_in_one_pass():
    request, loader = burning_case(hp=1, seed=0)
    request = with_burning(request, loader, HERO, FOE, hp=10)
    snapshot = request.state_snapshot
    effects = tuple(
        effect.model_copy(update={"effect_instance_id": f"burning-instance:{index}"})
        for index, effect in enumerate(snapshot.effect_states)
    )
    snapshot = snapshot.model_copy(update={"effect_states": effects})
    request = request.model_copy(update={"state_snapshot": snapshot})
    proposal = evaluate_turn_candidate(request, loader)
    assert proposal.evaluation["status"] == "accepted", proposal.evaluation["error"]
    events = proposal.evaluation["proposed_events"]
    damage = [event for event in events if isinstance(event, DamageApplied)]
    assert [(event.target_id, event.source_actor_id) for event in damage] == [
        (HERO, FOE),
        (FOE, HERO),
    ]
    rng = Random(0)
    assert [event.amount for event in damage] == [rng.randint(1, 4), rng.randint(1, 4)]
    assert proposal.evaluation["rng_transition"].next_state == RNGState.capture(rng)
    assert proposal.candidate_state.effect_states == effects
    result = execute(request, loader)
    assert apply_delta(snapshot, result).effect_states == effects


@pytest.mark.parametrize("latest_source", [HERO, FOE])
def test_same_target_independent_burning_uses_newest_source_once(latest_source):
    request, loader = burning_case(hp=10, seed=0)
    request = with_burning(request, loader, HERO, HERO, hp=10)
    snapshot = request.state_snapshot
    effects = tuple(
        effect.model_copy(update={"effect_instance_id": f"burning-instance:{index}"})
        for index, effect in enumerate(snapshot.effect_states)
    )
    if latest_source == FOE:
        effects = tuple(reversed(effects))
    snapshot = snapshot.model_copy(update={"effect_states": effects})
    request = request.model_copy(update={"state_snapshot": snapshot})
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    [damage] = [event for event in result.proposed_events if isinstance(event, DamageApplied)]
    assert (damage.target_id, damage.source_actor_id) == (HERO, latest_source)
    rng = Random(0)
    assert damage.amount == rng.randint(1, 4)
    assert result.rng_transition.next_state == RNGState.capture(rng)
    assert apply_delta(snapshot, result).effect_states == effects


def test_removing_newest_burning_reselects_the_surviving_instance():
    request, loader = burning_case(hp=10)
    request = with_burning(request, loader, HERO, HERO, hp=10)
    snapshot = request.state_snapshot
    first, second = (
        effect.model_copy(update={"effect_instance_id": f"burning-instance:{index}"})
        for index, effect in enumerate(snapshot.effect_states)
    )
    snapshot = snapshot.model_copy(update={"effect_states": (first, second)})
    _, selected = burning_turn_input(snapshot, loader)
    assert selected[HERO].effect == second
    assert selected[HERO].source_id == HERO
    remaining = snapshot.model_copy(update={"effect_states": (first,)})
    _, selected = burning_turn_input(remaining, loader)
    assert selected[HERO].effect == first
    assert selected[HERO].source_id == FOE


def test_many_independent_burning_instances_keep_their_order_and_damage_once():
    request, loader = burning_case(hp=10)
    snapshot = request.state_snapshot
    (template,) = snapshot.effect_states
    effects = tuple(
        template.model_copy(update={"effect_instance_id": f"burning-instance:{index}"})
        for index in range(64)
    )
    request = request.model_copy(
        update={"state_snapshot": snapshot.model_copy(update={"effect_states": effects})}
    )
    proposal = evaluate_turn_candidate(request, loader)
    assert proposal.evaluation["status"] == "accepted", proposal.evaluation["error"]
    assert proposal.candidate_state.effect_states == effects
    assert (
        len(
            [
                event
                for event in proposal.evaluation["proposed_events"]
                if isinstance(event, DamageApplied)
            ]
        )
        == 1
    )


@pytest.mark.parametrize("mutation", ["duplicate_instance", "duplicate_identity", "bad_second"])
def test_multiple_burning_validates_every_instance_before_rng(mutation):
    request, loader = burning_case(hp=10)
    request = with_burning(request, loader, HERO, FOE, hp=10)
    snapshot = request.state_snapshot
    first, second = snapshot.effect_states
    first = first.model_copy(update={"effect_instance_id": "burning-instance:shared"})
    second = second.model_copy(update={"effect_instance_id": "burning-instance:second"})
    if mutation == "duplicate_instance":
        second = second.model_copy(update={"effect_instance_id": first.effect_instance_id})
    elif mutation == "duplicate_identity":
        second = first
    else:
        second = second.model_copy(update={"disabled": True})
    request = request.model_copy(
        update={"state_snapshot": snapshot.model_copy(update={"effect_states": (first, second)})}
    )
    if mutation != "bad_second":
        with pytest.raises(ValidationError, match="duplicate effect identity"):
            execute(request, loader)
        return
    result = execute(request, loader)
    assert result.status == "unsupported"
    assert result.error.code == "turn.burning"
    assert result.proposed_events == ()
    assert result.state_delta is result.rng_transition is None


def test_burning_keeps_valid_runtime_instance_identity_through_pass():
    request, loader = burning_case(hp=10)
    snapshot = request.state_snapshot
    (effect,) = snapshot.effect_states
    identified = effect.model_copy(update={"effect_instance_id": "effect-instance:burning:1"})
    snapshot = snapshot.model_copy(update={"effect_states": (identified,)})
    request = request.model_copy(update={"state_snapshot": snapshot})
    proposal = evaluate_turn_candidate(request, loader)
    assert proposal.evaluation["status"] == "accepted", proposal.evaluation["error"]
    assert proposal.candidate_state.effect_states == (identified,)
    assert apply_delta(snapshot, execute(request, loader)).effect_states == (identified,)


def burning_with_lethargy(target):
    request, base_loader = haste_case(target=target)
    loader = MemoryAssetLoader(
        items=[base_loader.get_item(s) for s in base_loader.list_slugs("items")]
        + [BundledAssetLoader().get_item("alchemists-fire")],
        spells=[base_loader.get_spell(s) for s in base_loader.list_slugs("spells")],
        classes=[base_loader.get_class(s) for s in base_loader.list_slugs("classes")],
        subclasses=[base_loader.get_subclass(s) for s in base_loader.list_slugs("subclasses")],
        features=[base_loader.get_feature(s) for s in base_loader.list_slugs("features")],
        conditions=[base_loader.get_condition(s) for s in base_loader.list_slugs("conditions")],
    )
    request = request.model_copy(update={"ruleset_binding": ruleset_binding(loader)})
    request, _ = step(request, loader)
    request, _ = step(request, loader, actor_id=FOE, drop=True)
    state = request.state_snapshot.combat_state
    index = state.initiative_ids.index(target)
    outgoing = state.initiative_ids[index - 1]
    while state.initiative_ids[state.current_turn_index] != outgoing:
        request, _ = step(request, loader, actor_id=state.initiative_ids[state.current_turn_index])
        state = request.state_snapshot.combat_state
    request = with_burning(request, loader, outgoing, target, hp=1).model_copy(
        update={"actor_id": outgoing, "payload": CombatIntentPayload(intent_type="pass")}
    )
    return request, loader


@pytest.mark.parametrize("target", [HERO, FOE])
def test_burning_with_lethargy_uses_turn_end_or_refuses_unrepresentable_closure(target):
    request, loader = burning_with_lethargy(target)
    outgoing = request.actor_id
    result = execute(request, loader)
    if target == FOE:
        assert result.status == "unsupported", result.error
        assert result.error.code == "turn.burning_closure"
        assert result.proposed_events == ()
        assert result.state_delta is result.rng_transition is None
        return
    assert result.status == "accepted", result.error
    events = result.proposed_events
    [expired] = [e for e in events if isinstance(e, EffectExpired)]
    index = events.index(expired)
    assert events[index - 1] == TurnPhase(actor_id=HERO, phase="turn_end", round_number=2)
    assert [e.type for e in events[index + 1 : index + 4]] == [
        "condition_removed",
        "turn_ended",
        "turn_started",
    ]
    [removal] = [
        op for op in result.state_delta.operations if isinstance(op, EffectLifecycleUpdate)
    ]
    assert removal.expected_effect.id == expired.effect_id
    assert removal.effect is removal.lifecycle is removal.lineage is None
    after = apply_haste(request.state_snapshot, result)
    [retained] = after.effect_states
    assert retained.origin == f"item:alchemists-fire:{outgoing}"
    hero = next(a for a in after.character_states if a.entity_id == HERO)
    assert [c.condition for c in hero.conditions] == ["unconscious"]


def test_burning_knockout_candidate_keeps_its_actual_lethargy_turn_end():
    request, loader = burning_with_lethargy(HERO)
    snapshot = request.state_snapshot
    state = snapshot.combat_state
    rng = request.rng_context

    def phase(snapshot, actor_id, boundary, started_turn_serial, rng_context, *, status="accepted"):
        result = evaluate_turn_phase(
            snapshot,
            actor_id=actor_id,
            phase=boundary,
            started_turn_serial=started_turn_serial,
            schema_version=request.schema_version,
            ruleset_binding=request.ruleset_binding,
            rng_context=rng_context,
            loader=loader,
        )
        assert result.evaluation["status"] == status, result.evaluation["error"]
        return result

    result = phase(snapshot, request.actor_id, "turn_end", state.turn_serial, rng)
    ended = result.candidate_state
    cursor = ended.combat_state.model_copy(
        update={
            "current_turn_index": ended.combat_state.initiative_ids.index(HERO),
            "round_number": state.round_number + 1,
            "turn_serial": state.turn_serial + 1,
        }
    )
    incoming = ended.model_copy(update={"combat_state": cursor})
    result = phase(incoming, HERO, "turn_start", state.turn_serial, rng)
    entered = result.candidate_state
    assert result.actor_is_alive
    assert not result.actor_can_act
    assert [
        type(event)
        for event in result.evaluation["proposed_events"]
        if isinstance(event, (DeathSaveRolled, DamageApplied))
    ] == [DamageApplied]

    next_rng = rng.model_copy(update={"state": result.evaluation["rng_transition"].next_state})
    forged = entered.model_copy(
        update={
            "character_states": tuple(
                actor.model_copy(
                    update={
                        "conditions": [
                            c.model_copy(update={"source_entity_id": "implied:forged"})
                            if c.condition == "unconscious"
                            else c
                            for c in actor.conditions
                        ]
                    }
                )
                if actor.entity_id == HERO
                else actor
                for actor in entered.character_states
            )
        }
    )
    refused = phase(forged, HERO, "turn_end", cursor.turn_serial, next_rng, status="unsupported")
    assert refused.candidate_state is refused.evaluation["rng_transition"] is None
    result = phase(entered, HERO, "turn_end", cursor.turn_serial, next_rng)
    settled = result.candidate_state
    assert result.evaluation["rng_transition"].next_state == next_rng.state
    [expired] = [e for e in result.evaluation["proposed_events"] if isinstance(e, EffectExpired)]
    [removal] = [
        op
        for op in result.evaluation["state_delta"].operations
        if isinstance(op, EffectLifecycleUpdate)
    ]
    assert removal.expected_effect.id == expired.effect_id
    assert removal.effect is removal.lifecycle is removal.lineage is None
    assert settled.combat_state.last_ended_turn == (cursor.round_number, HERO)
    assert [e.id for e in settled.effect_states] == [BURNING_EFFECT_ID]
    hero = next(a for a in settled.character_states if a.entity_id == HERO)
    assert hero.hp_current == 0
    assert hero.is_alive
    assert [c.condition for c in hero.conditions] == ["unconscious"]
