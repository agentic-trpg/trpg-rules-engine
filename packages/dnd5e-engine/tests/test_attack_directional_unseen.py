"""Current attacks preserve both directions of unseen roll causes."""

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


def _unseen_attack(*, attacker_sees: bool | None, target_sees: bool | None):
    """Supply the two ordered directed sight pairs independently."""
    request, loader = _current_attack()
    request = request.model_copy(
        update={"schema_version": "engine-evaluation/49", "faerie_fire_visual_facts": ()}
    )
    facts = tuple(
        CreatureSightFact(
            need=need,
            visible=attacker_sees if need.observer_id == HERO else target_sees,
        )
        for need in attack_fact_needs(request, loader)
        if (attacker_sees if need.observer_id == HERO else target_sees) is not None
    )
    request = request.model_copy(update={"creature_sight_facts": facts})
    query = ActionAvailabilityRequest(
        schema_version="engine-availability/18",
        session_id=request.session_id,
        operation_kind=request.operation_kind,
        actor_id=request.actor_id,
        payload=request.payload,
        state_snapshot=request.state_snapshot,
        ruleset_binding=request.ruleset_binding,
        include_hit_preview=True,
        creature_sight_facts=facts,
        faerie_fire_visual_facts=(),
    )
    return request, query, loader


@pytest.mark.parametrize(
    ("attacker_sees", "target_sees", "mode", "adv", "dis"),
    [
        (True, True, "normal", False, False),
        (True, False, "advantage", True, False),
        (False, True, "disadvantage", False, True),
        (False, False, "normal", True, True),
    ],
)
def test_directed_unseen_sources_in_query_and_submit(attacker_sees, target_sees, mode, adv, dis):
    request, query, loader = _unseen_attack(attacker_sees=attacker_sees, target_sees=target_sees)
    preview = query_action_availability(query, loader=loader)
    assert preview.status == "available", preview.reason
    assert preview.hit_preview.status == "known"
    assert preview.hit_preview.mode == mode
    assert ("unseen" in preview.hit_preview.advantage_reasons) == adv
    assert ("unseen" in preview.hit_preview.disadvantage_reasons) == dis
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "accepted", result.error
    roll = next(event for event in result.proposed_events if isinstance(event, AttackRolled))
    assert roll.advantage == mode
    assert ("unseen" in roll.advantage_sources) == adv
    assert ("unseen" in roll.disadvantage_sources) == dis


@pytest.mark.parametrize("attacker_sees,target_sees", [(None, True), (True, None)])
def test_missing_directed_sight_does_not_roll(attacker_sees, target_sees):
    request, query, loader = _unseen_attack(attacker_sees=attacker_sees, target_sees=target_sees)
    preview = query_action_availability(query, loader=loader)
    assert preview.hit_preview.status == "unknown"
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "unsupported"
    assert result.proposed_events == ()
    assert result.rng_transition is None
