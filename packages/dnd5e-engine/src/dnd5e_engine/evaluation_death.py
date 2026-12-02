"""Shared admission of complete terminal death facts; no death rule inference."""

from collections.abc import Sequence

from dnd5e_srd_data.loader import AssetLoader
from dnd5e_srd_data.schema.condition import Condition as ConditionDefinition
from dnd5e_srd_data.schema.condition import ConditionEffectKind
from pydantic import ValidationError

from dnd5e_engine.evaluation_region_effect import is_fixed_combat_poisoned_condition
from dnd5e_engine.evaluation_state import CharacterStateV2, CombatSnapshot, ConditionRecord
from dnd5e_engine.rules.conditions import bound_condition_definitions, condition_matches_compiled
from dnd5e_engine.types.conditions import ActiveCondition


def death_consistency(snapshot: CombatSnapshot, *, allow_dying: bool = False) -> str | None:
    """Check actor, Death Saving Throw and Combat Encounter death records for consistency."""
    state = snapshot.combat_state
    actors = {actor.entity_id: actor for actor in snapshot.character_states}
    records = state.deaths_recorded
    if (
        len({r.target_id for r in records}) != len(records)
        or {r.target_id for r in records} != state.dead_ids
    ):
        return "death records must identify every dead actor exactly once"
    kinds = {"Character": "character", "Monster": "monster", "NPC": "npc"}
    for record in records:
        actor = actors.get(record.target_id)
        if (
            actor is None
            or actor.hp_current != 0
            or actor.is_alive
            or record.target_kind != kinds[actor.entity_type]
            or record.location_id != snapshot.scene_state.scene_id
            or (record.killer_id is not None and record.killer_id not in actors)
        ):
            return "death record contradicts actor, HP, life state, kind, location or killer"
    for actor in actors.values():
        if actor.entity_id not in state.dead_ids and (actor.hp_current == 0 or not actor.is_alive):
            if (
                allow_dying
                and actor.entity_type == "Character"
                and actor.hp_current == 0
                and actor.is_alive
            ):
                continue
            return "dying or dead actors without a terminal death record are not migrated"
    return None


def _is_permanent_implied_combat_condition(condition: ConditionRecord) -> bool:
    """Identify an implied condition without expiry, source-effect or save hooks."""
    return (
        condition.source_entity_id in {"implied:event", "implied:revive"}
        and condition.scope == "combat"
        and condition.duration_rounds is None
        and condition.save_dc is None
        and condition.source_effect_id is None
        and condition.exhaustion_level == 1
    )


def _direct_permanent_condition(condition: ConditionRecord) -> bool:
    """Identify a valid actor fact without scheduled or effect-owned lifecycle work.

    An existing event can be the durable source even when it has no source actor.
    """
    try:
        ActiveCondition.model_validate(condition.model_dump())
    except ValidationError:
        return False
    return (
        condition.duration_rounds is None
        and condition.save_dc is None
        and condition.source_effect_id is None
        and bool(condition.source_entity_id)
        and (
            not condition.source_entity_id.startswith("implied:")
            or condition.source_entity_id == "implied:event"
        )
    )


def _durable_turn_condition_failure(condition: ConditionRecord, loader: AssetLoader) -> str | None:
    """Verify a direct condition can use the phase computation's existing mechanics."""
    if not _direct_permanent_condition(condition):
        return "condition expiry, provenance or save hooks are not migrated"
    try:
        definitions = bound_condition_definitions((condition.condition,), loader)
    except ValueError as exc:
        return str(exc)
    if any(not condition_matches_compiled(definition) for definition in definitions.values()):
        return "condition clauses differ from the supported bound phase mechanics"
    return None


def durable_exhaustion_failure(
    conditions: Sequence[ConditionRecord],
    definition: ConditionDefinition | None,
    *,
    is_alive: bool,
) -> str | None:
    """Admit persisted canonical Exhaustion without creating a lifecycle or a death."""
    if (
        definition is None
        or definition.slug != "exhaustion"
        or not condition_matches_compiled(definition)
    ):
        return "Exhaustion condition differs from the bound canonical clauses"
    death_level = next(
        (
            clause.value
            for clause in definition.effects
            if clause.kind is ConditionEffectKind.DEATH_AT_LEVEL
        ),
        None,
    )
    if death_level is None:
        return "Exhaustion requires its bound death threshold"
    for condition in conditions:
        if not _direct_permanent_condition(condition):
            return "Exhaustion expiry, provenance or save hooks are not migrated"
        level = condition.exhaustion_level
        if not 1 <= level <= death_level or (is_alive and level == death_level):
            return "Exhaustion level contradicts the bound living/dead state"
    return None


def reviewed_terminal_unconscious(
    actor: CharacterStateV2, dead_ids: set[str], *, reviewed_exhaustion: bool = False
) -> bool:
    """Recognize the retained knockout condition after validated Character death."""
    conditions = [
        condition
        for condition in actor.conditions
        if not (reviewed_exhaustion and condition.condition == "exhaustion")
    ]
    return (
        actor.entity_type == "Character"
        and actor.entity_id in dead_ids
        and len(conditions) == 1
        and conditions[0].condition == "unconscious"
        and conditions[0].source_entity_id == "implied:event"
        and _is_permanent_implied_combat_condition(conditions[0])
    )


def turn_lifecycle_support_failure(
    snapshot: CombatSnapshot,
    *,
    reviewed_region_conditions: bool = False,
    reviewed_fear_presence: bool = False,
    reviewed_turn_incapacity: bool = False,
    reviewed_exhaustion: bool = False,
    durable_conditions_loader: AssetLoader | None = None,
) -> str | None:
    """Admit implied life conditions and direct durable fear in the reviewed slice.

    The optional fear profile carries no expiry, save hooks or effect lineage
    through ordinary attack or explicit Pass processing. The Turn profile also
    admits a permanent implied Incapacitated condition without lifecycle hooks.
    The caller can admit already checked durable Exhaustion. A supplied loader
    also admits direct non-expiring conditions with complete shared mechanics.
    """
    for actor in snapshot.character_states:
        for condition in actor.conditions:
            if reviewed_exhaustion and condition.condition == "exhaustion":
                continue
            if reviewed_region_conditions and is_fixed_combat_poisoned_condition(condition):
                continue
            if (
                reviewed_fear_presence
                and condition.condition == "frightened"
                and condition.scope == "combat"
                and condition.duration_rounds is None
                and condition.save_dc is None
                and condition.source_effect_id is None
                and not condition.source_entity_id.startswith("implied:")
            ):
                continue
            if (
                reviewed_turn_incapacity
                and condition.condition == "incapacitated"
                and _is_permanent_implied_combat_condition(condition)
            ):
                continue
            if condition.condition in {
                "unconscious",
                "prone",
            } and _is_permanent_implied_combat_condition(condition):
                if condition.condition == "unconscious" and actor.hp_current > 0:
                    return "unconscious source is outside the bounded dying state"
                continue
            if durable_conditions_loader is None:
                return "condition expiry, provenance or save hooks are not migrated"
            if failure := _durable_turn_condition_failure(condition, durable_conditions_loader):
                return failure
    return turn_life_consistency(snapshot)


def turn_life_consistency(snapshot: CombatSnapshot) -> str | None:
    """Check Death Saving Throw counters against living, stable and terminal actor facts."""
    for actor in snapshot.character_states:
        if actor.entity_id in snapshot.combat_state.dead_ids:
            continue
        saves = actor.death_saves
        if actor.hp_current > 0:
            if saves is not None and (saves.successes or saves.failures or saves.is_stable):
                return "living actor has stale death-save counters"
            continue
        if (
            not any(c.condition == "unconscious" for c in actor.conditions)
            and "unconscious" not in actor.condition_immunities
        ):
            return "dying Character requires its implied unconscious condition"
        if saves is not None and (saves.failures >= 3 or saves.is_stable != (saves.successes == 3)):
            return "nonterminal death saves contradict stable/dead status"
    return None
