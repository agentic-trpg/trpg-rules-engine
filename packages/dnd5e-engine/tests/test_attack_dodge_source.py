"""Dodge contributes only while its bearer sees the attacker and can move."""

import asyncio

import pytest

from dnd5e_engine.evaluation import evaluate
from dnd5e_engine.evaluation_attack import attack_fact_needs
from dnd5e_engine.evaluation_availability import (
    ActionAvailabilityRequest,
    query_action_availability,
)
from dnd5e_engine.evaluation_check_facts import CreatureSightFact
from dnd5e_engine.events import AttackRolled
from tests.evaluation_support import HERO
from tests.test_hit_preview import _current_attack


def _attack(
    *, dodging: bool, target_sees_attacker: bool, target_speed: int, target_prone: bool = False
):
    """Keep ordinary attack state fixed except the Dodge-owned target inputs."""
    request, loader = _current_attack(target_prone=target_prone)
    actors = tuple(
        actor.model_copy(update={"dodging": dodging, "base_speed": target_speed})
        if actor.entity_id != HERO
        else actor
        for actor in request.state_snapshot.character_states
    )
    snapshot = request.state_snapshot.model_copy(update={"character_states": actors})
    request = request.model_copy(
        update={
            "schema_version": "engine-evaluation/49",
            "state_snapshot": snapshot,
            "faerie_fire_visual_facts": (),
        }
    )
    facts = tuple(
        CreatureSightFact(
            need=need,
            visible=True if need.observer_id == HERO else target_sees_attacker,
        )
        for need in attack_fact_needs(request, loader)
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
    ("dodging", "sees", "speed", "prone", "mode", "dodge_source"),
    [
        (True, True, 30, False, "disadvantage", True),
        (True, False, 30, False, "advantage", False),
        (True, True, 0, False, "normal", False),
        (False, True, 30, False, "normal", False),
        (True, True, 30, True, "normal", True),
        (True, False, 30, True, "advantage", False),
    ],
)
def test_dodge_sight_speed_and_active_state_in_query_and_submission(
    dodging, sees, speed, prone, mode, dodge_source
):
    request, query, loader = _attack(
        dodging=dodging,
        target_sees_attacker=sees,
        target_speed=speed,
        target_prone=prone,
    )
    preview = query_action_availability(query, loader=loader)
    assert preview.status == "available", preview.reason
    assert preview.hit_preview.status == "known"
    assert preview.hit_preview.mode == mode
    assert ("dodge" in preview.hit_preview.disadvantage_reasons) == dodge_source
    assert ("target:Prone" in preview.hit_preview.advantage_reasons) == prone

    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "accepted", result.error
    roll = next(event for event in result.proposed_events if isinstance(event, AttackRolled))
    assert roll.advantage == mode
    assert ("dodge" in roll.disadvantage_sources) == dodge_source
    assert ("target:Prone" in roll.advantage_sources) == prone
