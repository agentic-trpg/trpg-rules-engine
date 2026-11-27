"""Fact requirements and early stages of the current ordinary attack contract."""

import asyncio

import pytest
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader

from dnd5e_engine import evaluation_attack, evaluation_availability
from dnd5e_engine.evaluation import evaluate
from dnd5e_engine.evaluation_actor import combatant
from dnd5e_engine.evaluation_attack import attack_fact_needs, attack_request_fact_needs
from dnd5e_engine.evaluation_availability import (
    ActionAvailabilityRequest,
    availability_attack_fact_needs,
    availability_attack_request_fact_needs,
    query_action_availability,
)
from dnd5e_engine.evaluation_check_facts import CreatureSightFact, CreatureSightNeed
from dnd5e_engine.evaluation_contracts import RuleEvaluationRequest
from dnd5e_engine.evaluation_pre_attack import sanctuary_application
from dnd5e_engine.evaluation_ruleset import ruleset_binding
from dnd5e_engine.spatial import parse_cell
from tests.evaluation_support import FOE, HERO, WEAPON, synthetic_loader
from tests.test_hit_preview import _current_attack


def _ordinary():
    """Use one bound current attack for Query and submit without host reads."""
    base, loader = _current_attack()
    request = RuleEvaluationRequest.model_validate(
        base.model_copy(
            update={"schema_version": "engine-evaluation/49", "faerie_fire_visual_facts": ()}
        )
    )
    query = ActionAvailabilityRequest(
        schema_version="engine-availability/18",
        session_id=request.session_id,
        operation_kind="combat.intent",
        actor_id=request.actor_id,
        payload=request.payload,
        state_snapshot=request.state_snapshot,
        ruleset_binding=request.ruleset_binding,
        include_hit_preview=True,
        faerie_fire_visual_facts=(),
    )
    return request, query, loader


def test_attack_fact_requirements_reuse_false_and_stop_on_missing_or_wrong_pair() -> None:
    """One read version keeps directed true, false, missing and unrelated distinct."""
    request, query, loader = _ordinary()
    needs = attack_fact_needs(request, loader)
    assert len(needs) == 2
    assert needs == availability_attack_fact_needs(query, loader)
    assert (needs[0].observer_id, needs[0].source_id) == (HERO, FOE)
    assert (needs[1].observer_id, needs[1].source_id) == (FOE, HERO)
    assert query_action_availability(query, loader=loader).hit_preview.status == "unknown"
    missing = asyncio.run(evaluate(request, loader=loader))
    assert missing.status == "unsupported"
    assert missing.rng_transition is None

    false_forward = CreatureSightFact(need=needs[0], visible=False)
    partial = request.model_copy(update={"creature_sight_facts": (false_forward,)})
    assert attack_fact_needs(partial, loader) == (needs[1],)
    assert availability_attack_fact_needs(
        query.model_copy(update={"creature_sight_facts": (false_forward,)}), loader
    ) == (needs[1],)
    assert asyncio.run(evaluate(partial, loader=loader)).rng_transition is None

    complete = partial.model_copy(
        update={
            "creature_sight_facts": (
                false_forward,
                CreatureSightFact(need=needs[1], visible=True),
            )
        }
    )
    assert attack_fact_needs(complete, loader) == ()
    assert asyncio.run(evaluate(complete, loader=loader)).status == "accepted"
    assert (
        query_action_availability(
            query.model_copy(update={"creature_sight_facts": complete.creature_sight_facts}),
            loader=loader,
        ).hit_preview.status
        == "known"
    )

    wrong = CreatureSightFact(need=CreatureSightNeed(observer_id=FOE, source_id=FOE), visible=True)
    unrelated = request.model_copy(
        update={"creature_sight_facts": (*complete.creature_sight_facts, wrong)}
    )
    rejected = asyncio.run(evaluate(unrelated, loader=loader))
    assert rejected.status == "unsupported"
    assert rejected.rng_transition is None
    with pytest.raises(ValueError, match="unique relevant pairs"):
        RuleEvaluationRequest.model_validate(
            complete.model_copy(update={"creature_sight_facts": (false_forward, false_forward)})
        )


def test_visual_missing_vs_confirmed_empty_is_stage_local() -> None:
    """A missing World list makes detail unknown, while confirmed empty proceeds."""
    request, query, loader = _ordinary()
    facts = tuple(
        CreatureSightFact(need=need, visible=True) for need in attack_fact_needs(request, loader)
    )
    request = request.model_copy(update={"creature_sight_facts": facts})
    query = query.model_copy(update={"creature_sight_facts": facts})
    missing = request.model_copy(update={"faerie_fire_visual_facts": None})
    query_missing = query.model_copy(update={"faerie_fire_visual_facts": None})
    assert query_action_availability(query_missing, loader=loader).status == "available"
    assert query_action_availability(query_missing, loader=loader).hit_preview.status == "unknown"
    refused = asyncio.run(evaluate(missing, loader=loader))
    assert refused.status == "unsupported"
    assert refused.rng_transition is None
    assert query_action_availability(query, loader=loader).hit_preview.status == "known"
    assert asyncio.run(evaluate(request, loader=loader)).status == "accepted"


def test_combined_fact_request_prepares_once_and_names_only_missing_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The host can get both World needs without a second target preparation."""
    request, query, loader = _ordinary()
    request = request.model_copy(update={"faerie_fire_visual_facts": None})
    query = query.model_copy(update={"faerie_fire_visual_facts": None})
    calls = 0
    original = evaluation_attack.prepare_attack

    def prepare(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(evaluation_attack, "prepare_attack", prepare)
    formal = attack_request_fact_needs(request, loader)
    assert calls == 1
    assert len(formal.sight) == 2
    assert formal.visual_target_id == FOE
    query_needs = availability_attack_request_fact_needs(query, loader)
    assert calls == 2
    assert query_needs == formal

    known = tuple(CreatureSightFact(need=need, visible=False) for need in formal.sight)
    filled = request.model_copy(
        update={"creature_sight_facts": known, "faerie_fire_visual_facts": ()}
    )
    assert attack_request_fact_needs(filled, loader).sight == ()
    assert attack_request_fact_needs(filled, loader).visual_target_id is None


def test_position_query_stops_before_occupancy_dependent_fact_reads() -> None:
    """A guessed cell does not name a hidden occupant or request its sight."""
    _request, query, loader = _ordinary()
    state = query.state_snapshot.combat_state
    x, y = parse_cell(state.actor_zone[HERO])
    occupied = set(state.actor_zone.values())
    grid = query.state_snapshot.scene_state.grid
    cell = next(
        f"{x + dx},{y + dy}"
        for dx, dy in ((1, 0), (0, 1), (1, 1), (-1, 0), (0, -1))
        if 0 <= x + dx < grid.width
        and 0 <= y + dy < grid.height
        and f"{x + dx},{y + dy}" not in occupied
    )
    position = query.model_copy(
        update={
            "payload": query.payload.model_copy(update={"target_id": None, "target_cell": cell})
        }
    )
    assert availability_attack_request_fact_needs(position, loader).sight == ()
    assert availability_attack_request_fact_needs(position, loader).visual_target_id is None
    result = query_action_availability(position, loader=loader)
    assert result.status == "available"
    assert result.hit_preview.status == "unknown"


def test_existing_early_reaction_refusal_skips_fact_preparation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A previously established reaction gate needs no attack sight or visual read."""
    request, query, loader = _ordinary()
    monkeypatch.setattr(
        evaluation_attack, "ordinary_attack_opportunity_failure", lambda *_: "pending reaction"
    )

    def no_prepare(*_args, **_kwargs):
        raise AssertionError("target preparation ran after the existing reaction refusal")

    monkeypatch.setattr(evaluation_attack, "prepare_attack", no_prepare)
    assert attack_request_fact_needs(request, loader).sight == ()
    assert attack_request_fact_needs(request, loader).visual_target_id is None
    assert availability_attack_request_fact_needs(query, loader).sight == ()
    assert availability_attack_request_fact_needs(query, loader).visual_target_id is None


def test_query_checks_pre_roll_gate_before_hit_projection(monkeypatch: pytest.MonkeyPatch) -> None:
    """A newly triggered gate precedes conditional hit odds without a save draw."""
    request, query, _ = _ordinary()
    loader = MemoryAssetLoader(
        items=[synthetic_loader().get_weapon(WEAPON)],
        spells=[BundledAssetLoader().get_spell("sanctuary")],
    )
    target = combatant(
        next(a for a in request.state_snapshot.character_states if a.entity_id == FOE)
    )
    ward = sanctuary_application(target, FOE, "wis", loader)
    snapshot = request.state_snapshot.model_copy(update={"effect_states": (ward,)})
    query = query.model_copy(
        update={"state_snapshot": snapshot, "ruleset_binding": ruleset_binding(loader)}
    )
    needs = availability_attack_fact_needs(query, loader)
    query = query.model_copy(
        update={
            "creature_sight_facts": tuple(
                CreatureSightFact(need=need, visible=True) for need in needs
            )
        }
    )
    calls: list[str] = []
    original_gate = evaluation_availability.prepare_pre_attack
    original_preview = evaluation_availability.preview_attack_hit

    def gate(*args, **kwargs):
        calls.append("gate")
        return original_gate(*args, **kwargs)

    def preview(*args, **kwargs):
        calls.append("hit")
        return original_preview(*args, **kwargs)

    monkeypatch.setattr(evaluation_availability, "prepare_pre_attack", gate)
    monkeypatch.setattr(evaluation_availability, "preview_attack_hit", preview)
    result = query_action_availability(query, loader=loader)
    assert result.status == "available"
    assert result.pre_attack_gate.status == "known"
    assert result.hit_preview.status == "known"
    assert calls == ["gate", "hit"]

    calls.clear()
    unknown_visual = query.model_copy(update={"faerie_fire_visual_facts": None})
    result = query_action_availability(unknown_visual, loader=loader)
    assert result.pre_attack_gate.status == "known"
    assert result.hit_preview.status == "unknown"
    assert calls == ["gate"]


def test_total_cover_ends_before_gate_hit_and_roll(monkeypatch: pytest.MonkeyPatch) -> None:
    """Known illegal target skips unrelated stages and never consumes RNG."""
    request, query, loader = _ordinary()
    target_cell = request.state_snapshot.combat_state.actor_zone[FOE]
    scene = request.state_snapshot.scene_state
    grid = scene.grid.model_copy(update={"cover_cells": {target_cell: "total"}})
    snapshot = request.state_snapshot.model_copy(
        update={"scene_state": scene.model_copy(update={"grid": grid})}
    )
    request = request.model_copy(update={"state_snapshot": snapshot})
    query = query.model_copy(update={"state_snapshot": snapshot})

    def later_stage(*_args, **_kwargs):
        raise AssertionError("later attack stage ran after target rejection")

    monkeypatch.setattr(evaluation_availability, "prepare_pre_attack", later_stage)
    monkeypatch.setattr(evaluation_availability, "preview_attack_hit", later_stage)
    assert availability_attack_fact_needs(query, loader) == ()
    assert attack_fact_needs(request, loader) == ()
    available = query_action_availability(query, loader=loader)
    assert available.status == "unavailable"
    assert available.hit_preview.status == "unknown"
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "rejected"
    assert result.rng_transition is None
    assert not result.proposed_events
