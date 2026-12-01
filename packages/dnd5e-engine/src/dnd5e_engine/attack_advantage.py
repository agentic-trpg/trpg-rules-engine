"""Directional sight preparation and source collection for one attack roll.

The fact check identifies exact observer/source pairs before a preview or roll.
The source adapter keeps the existing activity resolver as the rule calculator;
neither function reads live combat state or advances RNG.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from dnd5e_srd_data.schema.monster import MonsterTraitMechanic

from dnd5e_engine import attack_rules
from dnd5e_engine.activities.attack import _attack_roll_sources
from dnd5e_engine.activities.d20 import AdvantageSources
from dnd5e_engine.evaluation_check_facts import (
    AttackVisualEffectFact,
    CreatureSightFact,
    CreatureSightNeed,
)
from dnd5e_engine.rules.conditions import active_condition_names, conditions_block_actions
from dnd5e_engine.spatial import GridTopology
from dnd5e_engine.specs import GridScene

if TYPE_CHECKING:
    from dnd5e_srd_data.loader import AssetLoader
    from dnd5e_srd_data.schema.common import AttackActivity
    from dnd5e_srd_data.schema.item import Weapon

    from dnd5e_engine.activities.context import ActivityResolutionContext
    from dnd5e_engine.evaluation_preflight import AttackPlan, EmptyAttackPlan
    from dnd5e_engine.evaluation_state import CombatSnapshot
    from dnd5e_engine.types.combat import Combatant


@dataclass(frozen=True)
class AttackSightValues:
    """Known directed sight used by unseen, Dodge, fear and close ranged rules."""

    attacker_sees_target: bool
    target_sees_attacker: bool
    fear_source_visible: bool
    adjacent_enemy_sees_attacker: bool


@dataclass(frozen=True)
class EmptyPositionSightValues:
    """Only fear-source and adjacent-enemy sight matter for an empty cell."""

    fear_source_visible: bool
    adjacent_enemy_sees_attacker: bool


@dataclass(frozen=True)
class FaerieFireAttackSources:
    """Mode cause, exact source instances and separate Invisible suppression."""

    sources: AdvantageSources
    qualifying_effects: tuple[AttackVisualEffectFact, ...]
    suppresses_invisible: bool


def faerie_fire_attack_fact_target(plan: AttackPlan) -> str | None:
    """Declare the one World visual target after attack admission.

    A legal blind-position plan has no creature target and requires no visual
    target rows. The caller has already applied the ordinary attack preflight.
    """
    target = getattr(plan, "target", None)
    return target.entity_id if target is not None else None


def faerie_fire_binding_failure(
    facts: tuple[AttackVisualEffectFact, ...] | None, loader: AssetLoader
) -> str | None:
    """Reject a visual attack source absent from the bound reviewed spell.

    A known empty list has no Faerie Fire claim and needs no spell lookup.
    The comparison uses the same canonical spell asset required by its cast
    path; a mismatched overlay cannot silently grant this attack benefit.
    """
    if not facts:
        return None
    from dnd5e_srd_data.loader import BundledAssetLoader

    reviewed = BundledAssetLoader().get_spell("faerie-fire")
    if reviewed is None or loader.get_spell("faerie-fire") != reviewed:
        return "Faerie Fire visual attack source differs from reviewed bound spell"
    return None


def faerie_fire_attack_sources(
    facts: tuple[AttackVisualEffectFact, ...] | None,
    *,
    target_id: str,
    attacker_sees_target: bool,
) -> FaerieFireAttackSources | None:
    """Qualify active Faerie Fire outlines against one visible target.

    ``None`` means the World-owned fact list was not supplied. A known empty
    tuple yields no source. Exact instances remain available even though the
    existing directional mode token is the shared ``effect`` label.
    """
    if facts is None:
        return None
    seen: set[tuple[str, str]] = set()
    qualifying: list[AttackVisualEffectFact] = []
    suppresses_invisible = False
    for fact in facts:
        if fact.target_id != target_id:
            raise ValueError("visual attack fact has the wrong target")
        identity = (fact.source_id, fact.effect_id)
        if identity in seen:
            raise ValueError("duplicate visual attack effect identity")
        seen.add(identity)
        if fact.spell_id != "faerie-fire" or fact.effect_id != "outlined":
            raise ValueError("unsupported visual attack source")
        if fact.active and fact.suppresses_invisible:
            suppresses_invisible = True
        if fact.active and fact.visible_attack_advantage and attacker_sees_target:
            qualifying.append(fact)
    return FaerieFireAttackSources(
        sources=AdvantageSources(advantage=("effect",) if qualifying else ()),
        qualifying_effects=tuple(qualifying),
        suppresses_invisible=suppresses_invisible,
    )


def attack_advantage_fact_needs(
    snapshot: CombatSnapshot,
    plan: AttackPlan,
    facts: tuple[CreatureSightFact, ...] = (),
) -> tuple[CreatureSightNeed, ...]:
    """Request missing directed sight relationships for this admitted attack.

    Visibility from each combatant is independent. Close ranged attacks need
    the sight of capable adjacent hostiles; fear needs the sight of the exact
    effect source. Known false is a supplied fact, not a missing one.
    """
    forward, reverse, fear, nearby = _sight_groups(snapshot, plan)
    if forward is None or reverse is None:
        raise ValueError("creature attack requires a target")
    supplied = {fact.need for fact in facts}
    return tuple(
        need for need in dict.fromkeys((forward, reverse, *fear, *nearby)) if need not in supplied
    )


def _sight_groups(
    snapshot: CombatSnapshot, plan: AttackPlan | EmptyAttackPlan
) -> tuple[
    CreatureSightNeed | None,
    CreatureSightNeed | None,
    tuple[CreatureSightNeed, ...],
    tuple[CreatureSightNeed, ...],
]:
    """Keep rule memberships even when two rules need the same sight pair."""
    from dnd5e_engine.evaluation_checks import _condition_source_id

    actor = plan.actor
    target = getattr(plan, "target", None)
    forward = (
        CreatureSightNeed(observer_id=actor.entity_id, source_id=target.entity_id)
        if target is not None
        else None
    )
    reverse = (
        CreatureSightNeed(observer_id=target.entity_id, source_id=actor.entity_id)
        if target is not None
        else None
    )
    fear: list[CreatureSightNeed] = []
    nearby: list[CreatureSightNeed] = []
    for condition in actor.conditions:
        if condition.condition != "frightened":
            continue
        matches = (
            tuple(
                effect
                for effect in snapshot.effect_states
                if effect.id == condition.source_effect_id
                and effect.target_id == actor.entity_id
                and "frightened" in effect.statuses
                and not effect.disabled
            )
            if condition.source_effect_id is not None
            else ()
        )
        if condition.source_effect_id is not None and len(matches) != 1:
            raise ValueError("fear condition requires unique matching actor effect")
        source_id = _condition_source_id(condition, matches[0] if matches else None, "fear source")
        fear.append(CreatureSightNeed(observer_id=actor.entity_id, source_id=source_id))

    from dnd5e_engine.activities.attack import _attack_is_effectively_ranged

    ranged = _attack_is_effectively_ranged(plan.weapon, plan.distance_ft) or (
        plan.weapon is None
        and plan.activity.attack.type.value == "ranged"
        and plan.activity.attack.type.classification == "weapon"
    )
    if ranged:
        state = snapshot.combat_state
        topology = GridTopology(GridScene.model_validate(snapshot.scene_state.grid.model_dump()))

        def collect(hostile: Combatant, attacker: Combatant) -> bool:
            """Record a capable nearby enemy without assuming its sight."""
            nearby.append(
                CreatureSightNeed(observer_id=hostile.entity_id, source_id=attacker.entity_id)
            )
            return False

        attack_rules.hostile_adjacent_to_attacker(
            actor,
            plan.participants,
            allies=state.party_ids if actor.entity_id in state.party_ids else state.encounter_ids,
            dead_ids=state.dead_ids,
            positions=state.actor_zone,
            topology=topology,
            can_see=collect,
        )
    return forward, reverse, tuple(fear), tuple(nearby)


def attack_advantage_sight_values(
    snapshot: CombatSnapshot,
    plan: AttackPlan,
    facts: tuple[CreatureSightFact, ...],
) -> AttackSightValues | None:
    """Resolve complete sight without treating absence or conflict as false.

    A visible member proves an existential nearby-enemy condition; otherwise
    every eligible pair needs a known false result. Irrelevant or contradictory
    facts fail closed before any attack roll.
    """
    forward, reverse, fear, nearby = _sight_groups(snapshot, plan)
    if forward is None or reverse is None:
        raise ValueError("creature attack requires a target")
    required = tuple(dict.fromkeys((forward, reverse, *fear, *nearby)))
    required_set = set(required)
    known: dict[CreatureSightNeed, bool] = {}
    for fact in facts:
        if fact.need not in required_set:
            return None
        previous = known.get(fact.need)
        if previous is not None and previous != fact.visible:
            return None
        known[fact.need] = fact.visible
    if forward not in known or reverse not in known:
        return None
    for group in (fear, nearby):
        if not any(known.get(need, False) for need in group) and any(
            need not in known for need in group
        ):
            return None
    return AttackSightValues(
        attacker_sees_target=known[forward],
        target_sees_attacker=known[reverse],
        fear_source_visible=any(known.get(need, False) for need in fear),
        adjacent_enemy_sees_attacker=any(known.get(need, False) for need in nearby),
    )


def empty_position_advantage_fact_needs(
    snapshot: CombatSnapshot,
    plan: EmptyAttackPlan,
    facts: tuple[CreatureSightFact, ...] = (),
) -> tuple[CreatureSightNeed, ...]:
    """Request only fear-source and adjacent-enemy sight for an empty cell."""
    _forward, _reverse, fear, nearby = _sight_groups(snapshot, plan)
    supplied = {fact.need for fact in facts}
    return tuple(need for need in dict.fromkeys((*fear, *nearby)) if need not in supplied)


def empty_position_advantage_sight_values(
    snapshot: CombatSnapshot,
    plan: EmptyAttackPlan,
    facts: tuple[CreatureSightFact, ...],
) -> EmptyPositionSightValues | None:
    """Resolve attacker-only sight without inferring absent facts as false."""
    required = empty_position_advantage_fact_needs(snapshot, plan)
    required_set = set(required)
    known: dict[CreatureSightNeed, bool] = {}
    for fact in facts:
        if fact.need not in required_set:
            return None
        previous = known.get(fact.need)
        if previous is not None and previous != fact.visible:
            return None
        known[fact.need] = fact.visible
    _forward, _reverse, fear, nearby = _sight_groups(snapshot, plan)
    for group in (fear, nearby):
        if not any(known.get(need, False) for need in group) and any(
            need not in known for need in group
        ):
            return None
    return EmptyPositionSightValues(
        fear_source_visible=any(known.get(need, False) for need in fear),
        adjacent_enemy_sees_attacker=any(known.get(need, False) for need in nearby),
    )


def attack_monster_trait_facts(
    snapshot: CombatSnapshot, actor: Combatant, target: Combatant | None
) -> tuple[dict[str, bool], bool]:
    """Project Pack Tactics and Sunlight Sensitivity from fixed combat facts.

    The caller has already checked that the monster's trait list matches its
    bound stat block. A blind attack at an empty position has no Pack target.
    """
    pack = MonsterTraitMechanic.PACK_TACTICS in actor.trait_mechanics
    sun_sensitive = MonsterTraitMechanic.SUNLIGHT_SENSITIVITY in actor.trait_mechanics
    if not pack and not sun_sensitive:
        return {}, False
    state = snapshot.combat_state
    topology = GridTopology(GridScene.model_validate(snapshot.scene_state.grid.model_dump()))
    sunlight = sun_sensitive and topology.sunlight_on_cell(state.actor_zone[actor.entity_id])
    if target is None or not pack:
        return {}, sunlight
    side = state.party_ids if actor.entity_id in state.party_ids else state.encounter_ids
    target_cell = state.actor_zone[target.entity_id]
    adjacent = any(
        ally.entity_id in side
        and ally.entity_id != actor.entity_id
        and ally.is_alive
        and ally.hp_current > 0
        and not conditions_block_actions(active_condition_names(ally.conditions))
        and (distance := topology.distance_ft(state.actor_zone[ally.entity_id], target_cell))
        is not None
        and distance <= 5
        for ally in snapshot.character_states
    )
    return {target.entity_id: adjacent}, sunlight


def attack_advantage_sources(
    activity: AttackActivity,
    ctx: ActivityResolutionContext,
    target: Combatant,
    weapon: Weapon | None,
    *,
    distance_ft: int | None,
    target_conditions: list[str],
    governing_ability: str | None,
    heavy_disadvantage: bool,
) -> AdvantageSources:
    """Use the established per-roll collector, retaining both source directions."""
    sources, _ = _attack_roll_sources(
        activity,
        ctx,
        target,
        weapon,
        distance_ft=distance_ft,
        target_conditions=target_conditions,
        governing_ability=governing_ability,
        heavy_disadvantage=heavy_disadvantage,
    )
    return sources


def empty_position_advantage_sources(
    activity: AttackActivity,
    ctx: ActivityResolutionContext,
    weapon: Weapon | None,
    *,
    distance_ft: int | None,
    governing_ability: str | None,
    heavy_disadvantage: bool,
) -> AdvantageSources:
    """Collect attacker and range causes without manufacturing a target."""
    sources, _ = _attack_roll_sources(
        activity,
        ctx,
        None,
        weapon,
        distance_ft=distance_ft,
        target_conditions=[],
        governing_ability=governing_ability,
        heavy_disadvantage=heavy_disadvantage,
    )
    return sources
