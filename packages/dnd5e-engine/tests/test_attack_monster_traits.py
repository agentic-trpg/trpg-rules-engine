"""Bound monster attack traits use the same fixed facts in Query and submit."""

import asyncio

import pytest
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader
from dnd5e_srd_data.schema.monster import MonsterTraitMechanic

from dnd5e_engine.attack_advantage import attack_monster_trait_facts
from dnd5e_engine.evaluation import evaluate
from dnd5e_engine.evaluation_attack import attack_fact_needs
from dnd5e_engine.evaluation_availability import (
    ActionAvailabilityRequest,
    query_action_availability,
)
from dnd5e_engine.evaluation_check_facts import CreatureSightFact
from dnd5e_engine.evaluation_contracts import CombatIntentPayload
from dnd5e_engine.evaluation_ruleset import ruleset_binding
from dnd5e_engine.evaluation_state import CharacterStateV2, ConditionRecord
from dnd5e_engine.events import AttackRolled
from tests.evaluation_support import FOE, HERO, WEAPON
from tests.test_npc_availability import NPC_TEMPLATE, npc_case

ALLY = "mon:123456789abc"


def _trait_attack(
    *,
    adjacent: bool,
    sunlight: bool,
    amphibious: bool = False,
    target_prone: bool = False,
    target_sees_attacker: bool = True,
):
    """Supply a bound NPC and current positions with one actual ally."""
    request, _, _, old_loader = npc_case()
    canonical = BundledAssetLoader()
    traits = canonical.get_monster("kobold-warrior").special_abilities
    if amphibious:
        traits = [*traits, canonical.get_monster("giant-toad").special_abilities[0]]
    monster = old_loader.get_monster(NPC_TEMPLATE).model_copy(update={"special_abilities": traits})
    loader = MemoryAssetLoader(
        items=[old_loader.get_item(WEAPON)],
        monsters=[monster],
        conditions=[canonical.get_condition("prone")] if target_prone else [],
    )
    snapshot = request.state_snapshot
    actors = []
    for actor in snapshot.character_states:
        wire = actor.model_dump(mode="python")
        wire.pop("spells_known")
        wire.update(
            trait_mechanics=[trait.mechanic for trait in traits] if actor.entity_id == FOE else [],
            weapon_in_hands=None,
            held_weapon_instance_id=None,
            weapon_grip="none",
            other_hand_occupied=False,
        )
        if actor.entity_id == HERO and target_prone:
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
    actors = tuple(actors)
    foe = next(actor for actor in actors if actor.entity_id == FOE)
    actors += (foe.model_copy(update={"entity_id": ALLY, "trait_mechanics": []}),)
    state = snapshot.combat_state
    state = state.model_copy(
        update={
            "initiative_ids": (*state.initiative_ids, ALLY),
            "encounter_ids": state.encounter_ids | {ALLY},
            "actor_zone": {
                **state.actor_zone,
                FOE: "0,0",
                HERO: "1,0",
                ALLY: "1,1" if adjacent else "0,2",
            },
            "movement_ledgers": {**state.movement_ledgers, ALLY: state.movement_ledgers[FOE]},
            "xp_value_by_entity": {**state.xp_value_by_entity, ALLY: 0},
        }
    )
    grid = snapshot.scene_state.grid.model_copy(update={"sunlight": sunlight})
    scene = snapshot.scene_state.model_copy(update={"grid": grid})
    snapshot = snapshot.model_copy(
        update={
            "snapshot_schema_version": "engine-snapshot/20",
            "character_states": actors,
            "combat_state": state,
            "scene_state": scene,
        }
    )
    request = request.model_copy(
        update={
            "schema_version": "engine-evaluation/49",
            "state_snapshot": snapshot,
            "ruleset_binding": ruleset_binding(loader),
            "faerie_fire_visual_facts": (),
        }
    )
    facts = tuple(
        CreatureSightFact(
            need=need,
            visible=target_sees_attacker if need.observer_id == HERO else True,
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
    ("adjacent", "sunlight", "amphibious", "mode", "advantage", "disadvantage"),
    [
        (False, False, False, "normal", False, False),
        (True, False, False, "advantage", True, False),
        (False, True, False, "disadvantage", False, True),
        (True, True, False, "normal", True, True),
        (True, True, True, "normal", True, True),
    ],
)
def test_bound_monster_attack_traits_in_query_and_submit(
    adjacent, sunlight, amphibious, mode, advantage, disadvantage
):
    request, query, loader = _trait_attack(
        adjacent=adjacent, sunlight=sunlight, amphibious=amphibious
    )
    preview = query_action_availability(query, loader=loader)
    assert preview.status == "available", preview.reason
    assert preview.hit_preview.status == "known"
    assert preview.hit_preview.mode == mode
    assert ("trait:PackTactics" in preview.hit_preview.advantage_reasons) == advantage
    assert ("trait:SunlightSensitivity" in preview.hit_preview.disadvantage_reasons) == disadvantage
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "accepted", result.error
    roll = next(event for event in result.proposed_events if isinstance(event, AttackRolled))
    assert roll.advantage == mode
    assert ("trait:PackTactics" in roll.advantage_sources) == advantage
    assert ("trait:SunlightSensitivity" in roll.disadvantage_sources) == disadvantage


def test_four_distinct_bound_sources_keep_all_reasons_under_cancellation():
    """Pack, Prone and unseen remain distinct against sunlight on one roll."""
    request, query, loader = _trait_attack(
        adjacent=True,
        sunlight=True,
        target_prone=True,
        target_sees_attacker=False,
    )
    preview = query_action_availability(query, loader=loader)
    assert preview.status == "available", preview.reason
    assert preview.hit_preview.status == "known"
    assert preview.hit_preview.mode == "normal"
    assert set(preview.hit_preview.advantage_reasons) == {
        "trait:PackTactics",
        "target:Prone",
        "unseen",
    }
    assert preview.hit_preview.disadvantage_reasons == ("trait:SunlightSensitivity",)
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "accepted", result.error
    roll = next(event for event in result.proposed_events if isinstance(event, AttackRolled))
    assert roll.advantage == "normal"
    assert set(roll.advantage_sources) == {"trait:PackTactics", "target:Prone", "unseen"}
    assert roll.disadvantage_sources == ["trait:SunlightSensitivity"]


def test_sunlight_override_removes_only_sunlight_sensitivity():
    """A fixed local shade changes the sunlight clause, preserving Pack Tactics."""
    request, query, loader = _trait_attack(adjacent=True, sunlight=True)
    snapshot = request.state_snapshot
    grid = snapshot.scene_state.grid.model_copy(update={"sunlight_overrides": {"0,0": False}})
    snapshot = snapshot.model_copy(
        update={"scene_state": snapshot.scene_state.model_copy(update={"grid": grid})}
    )
    request = request.model_copy(update={"state_snapshot": snapshot})
    query = query.model_copy(update={"state_snapshot": snapshot})
    preview = query_action_availability(query, loader=loader)
    assert preview.status == "available", preview.reason
    assert preview.hit_preview.mode == "advantage"
    assert preview.hit_preview.advantage_reasons == ("trait:PackTactics",)
    assert "trait:SunlightSensitivity" not in preview.hit_preview.disadvantage_reasons
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "accepted", result.error
    roll = next(event for event in result.proposed_events if isinstance(event, AttackRolled))
    assert roll.advantage == "advantage"


def test_incapacitated_ally_does_not_supply_pack_tactics():
    """The typed helper checks the ally's current action-blocking condition."""
    request, _, _ = _trait_attack(adjacent=True, sunlight=False)
    snapshot = request.state_snapshot
    actors = tuple(
        actor.model_copy(
            update={
                "conditions": [
                    ConditionRecord(
                        condition="incapacitated",
                        source_entity_id="effect:test",
                        scope="combat",
                        duration_rounds=None,
                        save_dc=None,
                        applied_round=0,
                        exhaustion_level=1,
                        source_effect_id=None,
                    )
                ]
            }
        )
        if actor.entity_id == ALLY
        else actor
        for actor in snapshot.character_states
    )
    snapshot = snapshot.model_copy(update={"character_states": actors})
    attacker = next(actor for actor in actors if actor.entity_id == FOE)
    target = next(actor for actor in actors if actor.entity_id == HERO)
    assert attack_monster_trait_facts(snapshot, attacker, target) == ({HERO: False}, False)


@pytest.mark.parametrize("mismatch", [(), (MonsterTraitMechanic.PACK_TACTICS,)])
def test_bound_trait_projection_mismatch_stops_before_rng(mismatch):
    request, query, loader = _trait_attack(adjacent=True, sunlight=True)
    snapshot = request.state_snapshot
    actors = tuple(
        actor.model_copy(update={"trait_mechanics": list(mismatch)})
        if actor.entity_id == FOE
        else actor
        for actor in snapshot.character_states
    )
    snapshot = snapshot.model_copy(update={"character_states": actors})
    request = request.model_copy(update={"state_snapshot": snapshot})
    query = query.model_copy(update={"state_snapshot": snapshot})
    preview = query_action_availability(query, loader=loader)
    assert preview.status != "available"
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "unsupported"
    assert result.proposed_events == ()
    assert result.rng_transition is None


def test_unreviewed_bound_trait_still_stops_before_rng():
    """A typed but unimplemented combat trait cannot become a no-op."""
    request, query, loader = _trait_attack(adjacent=True, sunlight=False)
    monster = loader.get_monster(NPC_TEMPLATE)
    unreviewed = monster.special_abilities[0].model_copy(
        update={"slug": "unreviewed-swarm", "mechanic": MonsterTraitMechanic.SWARM}
    )
    monster = monster.model_copy(
        update={"special_abilities": [*monster.special_abilities, unreviewed]}
    )
    loader = MemoryAssetLoader(items=[loader.get_item(WEAPON)], monsters=[monster])
    snapshot = request.state_snapshot
    actors = tuple(
        actor.model_copy(
            update={"trait_mechanics": [*actor.trait_mechanics, MonsterTraitMechanic.SWARM]}
        )
        if actor.entity_id == FOE
        else actor
        for actor in snapshot.character_states
    )
    snapshot = snapshot.model_copy(update={"character_states": actors})
    binding = ruleset_binding(loader)
    request = request.model_copy(update={"state_snapshot": snapshot, "ruleset_binding": binding})
    query = query.model_copy(update={"state_snapshot": snapshot, "ruleset_binding": binding})
    preview = query_action_availability(query, loader=loader)
    assert preview.status != "available"
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "unsupported"
    assert result.proposed_events == ()
    assert result.rng_transition is None


def test_reviewed_attack_traits_survive_neutral_turn_progression():
    """A sunlit Kobold can end its turn without a false trait admission failure."""
    request, _, loader = _trait_attack(adjacent=True, sunlight=True)
    request = request.model_copy(
        update={
            "payload": CombatIntentPayload(intent_type="pass", source_id=FOE),
            "creature_sight_facts": (),
            "faerie_fire_visual_facts": None,
        }
    )
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "accepted", result.error
