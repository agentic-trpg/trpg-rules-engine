"""Current attack facts distinguish two durable fear sources and their sight."""

import asyncio

import pytest
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader

from dnd5e_engine.evaluation import evaluate
from dnd5e_engine.evaluation_attack import attack_fact_needs
from dnd5e_engine.evaluation_availability import (
    ActionAvailabilityRequest,
    query_action_availability,
)
from dnd5e_engine.evaluation_check_facts import CreatureSightFact, CreatureSightNeed
from dnd5e_engine.evaluation_ruleset import ruleset_binding
from dnd5e_engine.evaluation_state import ConditionRecord
from dnd5e_engine.events import AttackRolled
from tests.evaluation_support import FOE, HERO, WEAPON
from tests.test_hit_preview import _current_attack

SOURCES = ("mon:0123456789ab", "mon:abcdef123456")


def _fear_attack(*, visible: tuple[bool | None, bool | None], prone: bool = False):
    """Build a public attack with two separately sourced durable conditions."""
    request, old_loader = _current_attack(target_prone=prone)
    canonical = BundledAssetLoader()
    conditions = [canonical.get_condition("frightened")]
    if prone:
        conditions.append(canonical.get_condition("prone"))
    loader = MemoryAssetLoader(items=[old_loader.get_item(WEAPON)], conditions=conditions)
    actors = tuple(
        actor.model_copy(
            update={
                "conditions": [
                    *actor.conditions,
                    *(
                        ConditionRecord(
                            condition="frightened",
                            source_entity_id=source,
                            scope="combat",
                            duration_rounds=None,
                            save_dc=None,
                            applied_round=0,
                            exhaustion_level=1,
                            source_effect_id=None,
                        )
                        for source in SOURCES
                    ),
                ]
            }
        )
        if actor.entity_id == HERO
        else actor
        for actor in request.state_snapshot.character_states
    )
    foe = next(actor for actor in actors if actor.entity_id == FOE)
    actors += tuple(
        foe.model_copy(update={"entity_id": source, "name": f"Fear source {index}"})
        for index, source in enumerate(SOURCES)
    )
    state = request.state_snapshot.combat_state
    grid = request.state_snapshot.scene_state.grid
    state = state.model_copy(
        update={
            "initiative_ids": (*state.initiative_ids, *SOURCES),
            "encounter_ids": state.encounter_ids | set(SOURCES),
            "actor_zone": {
                **state.actor_zone,
                SOURCES[0]: f"{grid.width - 1},{grid.height - 1}",
                SOURCES[1]: f"{grid.width - 2},{grid.height - 1}",
            },
            "movement_ledgers": {
                **state.movement_ledgers,
                **{source: state.movement_ledgers[FOE] for source in SOURCES},
            },
            "xp_value_by_entity": {
                **state.xp_value_by_entity,
                **{source: state.xp_value_by_entity[FOE] for source in SOURCES},
            },
        }
    )
    snapshot = request.state_snapshot.model_copy(
        update={"character_states": actors, "combat_state": state}
    )
    request = request.model_copy(
        update={
            "schema_version": "engine-evaluation/49",
            "state_snapshot": snapshot,
            "ruleset_binding": ruleset_binding(loader),
            "faerie_fire_visual_facts": (),
        }
    )
    available = dict(zip(SOURCES, visible, strict=True))
    facts = tuple(
        CreatureSightFact(
            need=need,
            visible=available[need.source_id]
            if need.observer_id == HERO and need.source_id in available
            else True,
        )
        for need in attack_fact_needs(request, loader)
        if need.observer_id != HERO
        or need.source_id not in available
        or available[need.source_id] is not None
    )
    request = request.model_copy(update={"creature_sight_facts": facts})
    query = ActionAvailabilityRequest(
        schema_version="engine-availability/18",
        session_id=request.session_id,
        operation_kind=request.operation_kind,
        actor_id=request.actor_id,
        payload=request.payload,
        state_snapshot=snapshot,
        ruleset_binding=request.ruleset_binding,
        include_hit_preview=True,
        creature_sight_facts=facts,
        faerie_fire_visual_facts=(),
    )
    return request, query, loader


@pytest.mark.parametrize(
    ("visible", "prone", "mode", "fear_source"),
    [
        ((False, False), False, "normal", False),
        ((True, False), False, "disadvantage", True),
        ((False, True), False, "disadvantage", True),
        ((True, True), False, "disadvantage", True),
        ((True, False), True, "normal", True),
    ],
)
def test_two_fear_sources_and_prone_cancellation(visible, prone, mode, fear_source):
    request, query, loader = _fear_attack(visible=visible, prone=prone)
    preview = query_action_availability(query, loader=loader)
    assert preview.status == "available", preview.reason
    assert preview.hit_preview.status == "known"
    assert preview.hit_preview.mode == mode
    assert ("attacker:Frightened" in preview.hit_preview.disadvantage_reasons) == fear_source
    assert ("target:Prone" in preview.hit_preview.advantage_reasons) == prone
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "accepted", result.error
    roll = next(event for event in result.proposed_events if isinstance(event, AttackRolled))
    assert roll.advantage == mode
    assert ("attacker:Frightened" in roll.disadvantage_sources) == fear_source
    assert ("target:Prone" in roll.advantage_sources) == prone


@pytest.mark.parametrize("visible", [(None, False), (False, None), (None, None)])
def test_missing_fear_pair_keeps_preview_unknown_and_formal_roll_unmade(visible):
    request, query, loader = _fear_attack(visible=visible)
    preview = query_action_availability(query, loader=loader)
    assert preview.hit_preview.status == "unknown"
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "unsupported"
    assert result.rng_transition is None
    assert result.proposed_events == ()


@pytest.mark.parametrize(
    "visible,missing", [((True, None), SOURCES[1]), ((None, True), SOURCES[0])]
)
def test_known_visible_source_fixes_mode_but_other_source_evidence_is_still_required(
    visible, missing
):
    request, query, loader = _fear_attack(visible=visible)
    assert CreatureSightNeed(observer_id=HERO, source_id=missing) in attack_fact_needs(
        request, loader
    )
    preview = query_action_availability(query, loader=loader)
    assert preview.hit_preview.status == "known"
    assert preview.hit_preview.mode == "disadvantage"
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "accepted", result.error
    roll = next(event for event in result.proposed_events if isinstance(event, AttackRolled))
    assert roll.advantage == "disadvantage"
