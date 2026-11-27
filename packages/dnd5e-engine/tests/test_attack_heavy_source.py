"""A bound Heavy melee weapon contributes its exact attack source at the threshold."""

import asyncio

import pytest
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader

from dnd5e_engine.evaluation import evaluate
from dnd5e_engine.evaluation_attack import attack_fact_needs
from dnd5e_engine.evaluation_availability import (
    ActionAvailabilityRequest,
    query_action_availability,
)
from dnd5e_engine.evaluation_check_facts import CreatureSightFact
from dnd5e_engine.evaluation_contracts import RuleEvaluationRequest
from dnd5e_engine.evaluation_ruleset import ruleset_binding
from dnd5e_engine.evaluation_state import CharacterStateV2, InventoryEntry, InventoryState
from dnd5e_engine.events import AttackRolled
from tests.evaluation_support import HERO
from tests.test_stateless_weapons import weapon_case


def _heavy_attack(strength: int):
    """Convert the legacy fixture into a current inventory-backed attack."""
    request, _, _, _ = weapon_case("greatsword", two_handed=True, strength=strength)
    weapon = BundledAssetLoader().get_weapon("greatsword")
    loader = MemoryAssetLoader(items=[weapon])
    actors = []
    for actor in request.state_snapshot.character_states:
        wire = actor.model_dump(mode="python")
        wire.pop("spells_known")
        if actor.entity_id == HERO:
            wire["held_weapon_instance_id"] = "weapon:held"
        actors.append(CharacterStateV2.model_validate(wire))
    snapshot = request.state_snapshot.model_copy(
        update={
            "snapshot_schema_version": "engine-snapshot/20",
            "character_states": tuple(actors),
            "inventory_state": InventoryState(
                entries=(
                    InventoryEntry(
                        instance_id="weapon:held",
                        owner_id=HERO,
                        item_slug="greatsword",
                        quantity=1,
                        charges_remaining_per_unit=0,
                        accessible=True,
                    ),
                )
            ),
        }
    )
    payload = request.payload.model_copy(
        update={"weapon_id": None, "weapon_instance_id": "weapon:held"}
    )
    request = RuleEvaluationRequest.model_validate(
        request.model_copy(
            update={
                "schema_version": "engine-evaluation/49",
                "state_snapshot": snapshot,
                "payload": payload,
                "ruleset_binding": ruleset_binding(loader),
                "faerie_fire_visual_facts": (),
            }
        )
    )
    facts = tuple(
        CreatureSightFact(need=need, visible=True) for need in attack_fact_needs(request, loader)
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
    ("strength", "mode", "heavy"),
    [(12, "disadvantage", True), (13, "normal", False), (14, "normal", False)],
)
def test_heavy_melee_threshold_in_query_and_submit(strength, mode, heavy):
    request, query, loader = _heavy_attack(strength)
    preview = query_action_availability(query, loader=loader)
    assert preview.status == "available", preview.reason
    assert preview.hit_preview.status == "known"
    assert preview.hit_preview.mode == mode
    assert ("weapon:Heavy" in preview.hit_preview.disadvantage_reasons) == heavy
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "accepted", result.error
    roll = next(event for event in result.proposed_events if isinstance(event, AttackRolled))
    assert roll.advantage == mode
    assert ("weapon:Heavy" in roll.disadvantage_sources) == heavy
