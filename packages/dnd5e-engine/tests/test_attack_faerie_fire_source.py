"""Faerie Fire attack source through current Query and formal evaluation APIs."""

import asyncio

import pytest
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader

from dnd5e_engine.evaluation import evaluate
from dnd5e_engine.evaluation_attack import attack_fact_needs, attack_visual_fact_target
from dnd5e_engine.evaluation_availability import (
    ActionAvailabilityRequest,
    query_action_availability,
)
from dnd5e_engine.evaluation_check_facts import (
    AttackVisualEffectFact,
    CreatureSightFact,
)
from dnd5e_engine.evaluation_contracts import RuleEvaluationRequest
from dnd5e_engine.evaluation_ruleset import ruleset_binding
from dnd5e_engine.events import AttackRolled
from tests.evaluation_support import FOE, HERO, WEAPON
from tests.test_hit_preview import _current_attack


def _visual(*, active: bool = True, visible_attack_advantage: bool = True):
    """Represent one fixed World outline at the attack's read version."""
    return AttackVisualEffectFact(
        source_id="visual:cast-one",
        effect_id="outlined",
        spell_id="faerie-fire",
        target_id=FOE,
        active=active,
        visible_attack_advantage=visible_attack_advantage,
        suppresses_invisible=True,
    )


def _inputs(*, visual_facts, attacker_sees_target: bool = True, bound_spell: bool = True):
    """Use the reviewed ordinary weapon and optional bound Faerie asset."""
    base, old_loader = _current_attack()
    spell = BundledAssetLoader().get_spell("faerie-fire")
    assert spell is not None
    loader = MemoryAssetLoader(
        items=[old_loader.get_item(WEAPON)], spells=[spell] if bound_spell else []
    )
    request = RuleEvaluationRequest.model_validate(
        base.model_copy(
            update={
                "schema_version": "engine-evaluation/49",
                "ruleset_binding": ruleset_binding(loader),
                "faerie_fire_visual_facts": visual_facts,
            }
        )
    )
    needs = attack_fact_needs(request, loader)
    sight = tuple(
        CreatureSightFact(
            need=need,
            visible=attacker_sees_target if need.observer_id == HERO else True,
        )
        for need in needs
    )
    request = request.model_copy(update={"creature_sight_facts": sight})
    query = ActionAvailabilityRequest(
        schema_version="engine-availability/18",
        session_id=request.session_id,
        operation_kind=request.operation_kind,
        actor_id=request.actor_id,
        payload=request.payload,
        state_snapshot=request.state_snapshot,
        ruleset_binding=request.ruleset_binding,
        include_hit_preview=True,
        creature_sight_facts=sight,
        faerie_fire_visual_facts=visual_facts,
    )
    return request, query, loader


@pytest.mark.parametrize(
    ("facts", "visible", "mode"),
    [
        ((_visual(),), True, "advantage"),
        (
            (_visual(), _visual().model_copy(update={"source_id": "visual:cast-two"})),
            True,
            "advantage",
        ),
        ((_visual(),), False, "disadvantage"),
        ((_visual(active=False),), True, "normal"),
        ((), True, "normal"),
    ],
)
def test_current_query_and_submit_apply_exact_visual_source(facts, visible, mode):
    request, query, loader = _inputs(visual_facts=facts, attacker_sees_target=visible)
    assert attack_visual_fact_target(request, loader) == FOE
    preview = query_action_availability(query, loader=loader)
    assert preview.status == "available", preview.reason
    assert preview.hit_preview is not None
    assert preview.hit_preview.status == "known"
    assert preview.hit_preview.mode == mode
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "accepted", result.error
    roll = next(event for event in result.proposed_events if isinstance(event, AttackRolled))
    assert roll.advantage == mode
    assert roll.visual_effect_instances == (
        tuple(
            (fact.source_id, fact.effect_id)
            for fact in facts
            if fact.active and fact.visible_attack_advantage
        )
        if visible
        else ()
    )
    if mode == "advantage":
        assert "effect" in roll.advantage_sources
    else:
        assert "effect" not in roll.advantage_sources


def test_missing_visual_facts_and_unbound_spell_do_not_grant_advantage():
    missing_request, missing_query, loader = _inputs(visual_facts=None)
    assert query_action_availability(missing_query, loader=loader).hit_preview.status == "unknown"
    assert asyncio.run(evaluate(missing_request, loader=loader)).status != "accepted"
    unbound_request, unbound_query, unbound = _inputs(visual_facts=(_visual(),), bound_spell=False)
    assert query_action_availability(unbound_query, loader=unbound).hit_preview.status == "unknown"
    assert asyncio.run(evaluate(unbound_request, loader=unbound)).status != "accepted"


@pytest.mark.parametrize(
    "facts",
    [(_visual().model_copy(update={"target_id": "wrong"}),), (_visual(), _visual())],
)
def test_public_query_and_submit_reject_wrong_or_duplicate_visual_fact(facts):
    request, query, loader = _inputs(visual_facts=facts)
    available = query_action_availability(query, loader=loader)
    assert available.hit_preview is not None
    assert available.hit_preview.status == "unknown"
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status != "accepted"
    assert result.rng_transition is None
