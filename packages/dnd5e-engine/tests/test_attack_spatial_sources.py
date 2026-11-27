"""Current attack Query and submission apply spatial roll causes and exceptions."""

import asyncio

import pytest
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader
from dnd5e_srd_data.schema.common import Range

from dnd5e_engine.evaluation import evaluate
from dnd5e_engine.evaluation_attack import attack_fact_needs
from dnd5e_engine.evaluation_availability import (
    ActionAvailabilityRequest,
    query_action_availability,
)
from dnd5e_engine.evaluation_check_facts import CreatureSightFact
from dnd5e_engine.evaluation_contracts import RuleEvaluationRequest
from dnd5e_engine.evaluation_ruleset import ruleset_binding
from dnd5e_engine.evaluation_state import (
    CharacterStateV2,
    ConditionRecord,
    InventoryEntry,
    InventoryState,
)
from dnd5e_engine.events import AttackRolled
from tests.evaluation_support import FOE, HERO, WEAPON
from tests.test_hit_preview import _current_attack
from tests.test_stateless_weapons import weapon_case

NEIGHBOR = "mon:123456789abc"
RANGED = "synthetic-training-bow"


def _spatial_attack(
    slug: str,
    *,
    distance: int,
    prone: bool = False,
    neighbor: bool = False,
    neighbor_incapacitated: bool = False,
    neighbor_sees: bool = True,
    incapacity_duration: int | None = None,
):
    """Use a bound weapon, actual grid positions, and directed sight facts."""
    if slug == RANGED:
        request, old_loader = _current_attack()
        weapon = old_loader.get_weapon(WEAPON).model_copy(
            update={
                "slug": RANGED,
                "name": "Training bow",
                "weapon_category": "simple_ranged",
                "range": Range(kind="ranged", value=20, long=60, units="ft"),
            }
        )
        state = request.state_snapshot.combat_state
        state = state.model_copy(update={"actor_zone": {**state.actor_zone, FOE: f"{distance},0"}})
        request = request.model_copy(
            update={
                "state_snapshot": request.state_snapshot.model_copy(update={"combat_state": state})
            }
        )
    else:
        request, _, _, _ = weapon_case(
            slug, two_handed=slug == "glaive", distance=distance, strength=16
        )
        weapon = BundledAssetLoader().get_weapon(slug)
    canonical = BundledAssetLoader()
    conditions = [canonical.get_condition("prone")] if prone else []
    if neighbor_incapacitated:
        conditions.append(canonical.get_condition("incapacitated"))
    loader = MemoryAssetLoader(items=[weapon], conditions=conditions)
    actors = []
    for actor in request.state_snapshot.character_states:
        wire = actor.model_dump(mode="python")
        wire.pop("spells_known")
        if actor.entity_id == HERO:
            wire["held_weapon_instance_id"] = "weapon:held"
            if slug == RANGED:
                wire["weapon_in_hands"] = RANGED
                wire["carried_item_slugs"] = (RANGED,)
        if actor.entity_id == FOE and prone:
            wire["conditions"] = [
                *wire["conditions"],
                ConditionRecord(
                    condition="prone",
                    source_entity_id="implied:event",
                    scope="combat",
                    duration_rounds=None,
                    save_dc=None,
                    applied_round=0,
                    exhaustion_level=1,
                    source_effect_id=None,
                ),
            ]
        actors.append(CharacterStateV2.model_validate(wire))
    if neighbor:
        foe = next(actor for actor in actors if actor.entity_id == FOE)
        conditions = (
            [
                ConditionRecord(
                    condition="incapacitated",
                    source_entity_id="implied:event",
                    scope="combat",
                    duration_rounds=incapacity_duration,
                    save_dc=None,
                    applied_round=0,
                    exhaustion_level=1,
                    source_effect_id=None,
                )
            ]
            if neighbor_incapacitated
            else []
        )
        actors.append(foe.model_copy(update={"entity_id": NEIGHBOR, "conditions": conditions}))
    state = request.state_snapshot.combat_state
    if neighbor:
        state = state.model_copy(
            update={
                "initiative_ids": (*state.initiative_ids, NEIGHBOR),
                "encounter_ids": state.encounter_ids | {NEIGHBOR},
                "actor_zone": {**state.actor_zone, NEIGHBOR: "0,1"},
                "movement_ledgers": {
                    **state.movement_ledgers,
                    NEIGHBOR: state.movement_ledgers[FOE],
                },
                "xp_value_by_entity": {
                    **state.xp_value_by_entity,
                    NEIGHBOR: 0,
                },
            }
        )
    snapshot = request.state_snapshot.model_copy(
        update={
            "snapshot_schema_version": "engine-snapshot/20",
            "character_states": tuple(actors),
            "combat_state": state,
            "inventory_state": InventoryState(
                entries=(
                    InventoryEntry(
                        instance_id="weapon:held",
                        owner_id=HERO,
                        item_slug=slug,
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
        CreatureSightFact(
            need=need,
            visible=neighbor_sees if need.observer_id == NEIGHBOR else True,
        )
        for need in attack_fact_needs(request, loader)
    )
    request = request.model_copy(update={"creature_sight_facts": facts})
    query = ActionAvailabilityRequest(
        schema_version="engine-availability/18",
        session_id=request.session_id,
        operation_kind=request.operation_kind,
        actor_id=request.actor_id,
        payload=payload,
        state_snapshot=snapshot,
        ruleset_binding=request.ruleset_binding,
        include_hit_preview=True,
        creature_sight_facts=facts,
        faerie_fire_visual_facts=(),
    )
    return request, query, loader


@pytest.mark.parametrize(
    ("distance", "mode", "direction"),
    [(1, "advantage", "advantage"), (2, "disadvantage", "disadvantage")],
)
def test_prone_five_foot_split_in_query_and_submit(distance, mode, direction):
    request, query, loader = _spatial_attack("glaive", distance=distance, prone=True)
    preview = query_action_availability(query, loader=loader)
    assert preview.status == "available", preview.reason
    assert preview.hit_preview.status == "known"
    assert preview.hit_preview.mode == mode
    assert "target:Prone" in getattr(preview.hit_preview, f"{direction}_reasons")
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "accepted", result.error
    roll = next(event for event in result.proposed_events if isinstance(event, AttackRolled))
    assert roll.advantage == mode
    assert "target:Prone" in getattr(roll, f"{direction}_sources")


@pytest.mark.parametrize(
    ("incapacitated", "sees", "mode", "penalty"),
    [
        (False, True, "disadvantage", True),
        (True, True, "normal", False),
        (False, False, "normal", False),
    ],
)
def test_ranged_attack_adjacent_hostile_exceptions_in_query_and_submit(
    incapacitated, sees, mode, penalty
):
    request, query, loader = _spatial_attack(
        RANGED,
        distance=2,
        neighbor=True,
        neighbor_incapacitated=incapacitated,
        neighbor_sees=sees,
    )
    preview = query_action_availability(query, loader=loader)
    assert preview.status == "available", preview.reason
    assert preview.hit_preview.status == "known"
    assert preview.hit_preview.mode == mode
    assert ("ranged_in_melee" in preview.hit_preview.disadvantage_reasons) == penalty
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "accepted", result.error
    roll = next(event for event in result.proposed_events if isinstance(event, AttackRolled))
    assert roll.advantage == mode
    assert ("ranged_in_melee" in roll.disadvantage_sources) == penalty


def test_timed_incapacity_is_not_admitted_as_a_durable_exception():
    """The attack slice has no expiry lifecycle for a timed adjacent condition."""
    request, query, loader = _spatial_attack(
        RANGED,
        distance=2,
        neighbor=True,
        neighbor_incapacitated=True,
        incapacity_duration=1,
    )
    preview = query_action_availability(query, loader=loader)
    assert preview.status == "unknown"
    assert preview.reason.code == "snapshot.capability"
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "unsupported"
    assert result.proposed_events == ()
    assert result.rng_transition is None
