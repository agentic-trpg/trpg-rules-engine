"""Reviewed invocation dependencies without removing any input facts."""

from dnd5e_srd_data.loader import AssetLoader
from dnd5e_srd_data.schema.monster import MonsterTraitMechanic

from dnd5e_engine.evaluation_class_dependencies import class_dependencies
from dnd5e_engine.evaluation_death import turn_lifecycle_support_failure
from dnd5e_engine.evaluation_equipment_dependencies import (
    HEALING_POTION_SLUG,
    reviewed_healing_potion_owners,
)
from dnd5e_engine.evaluation_preflight import snapshot_support_failure, template_support_failure
from dnd5e_engine.evaluation_reactions import reaction_dependencies
from dnd5e_engine.evaluation_ruleset import get_default_ruleset
from dnd5e_engine.evaluation_state import CharacterStateV2, CombatSnapshot


def attack_spell_dependencies(
    snapshot: CombatSnapshot, loader: AssetLoader, target_id: str
) -> str | None:
    """Check instant spell attack and turn dependencies on a plain combat snapshot."""
    if snapshot.combat_state.pending_reactions:
        return "instant spell attack reactions are not migrated"
    if any(actor.trait_mechanics for actor in snapshot.character_states):
        return "unreviewed spell attack or damage trait"
    return (
        healing_dependencies(snapshot, loader, target_id, allow_stowed_healing_potions=True)
        or template_support_failure(snapshot, loader)
        or turn_lifecycle_support_failure(snapshot)
    )


def invocation_dependencies(
    snapshot: CombatSnapshot,
    loader: AssetLoader,
    target_id: str,
    *,
    damaging: bool,
    ordinary_spell: bool = False,
    lore_healing_caster_id: str | None = None,
    cure_wounds_caster_id: str | None = None,
) -> str | None:
    """Check invocation dependencies, allowing stowed stock for ordinary instant spells."""
    if not damaging:
        return healing_dependencies(
            snapshot,
            loader,
            target_id,
            allow_stowed_healing_potions=ordinary_spell,
            lore_healing_caster_id=lore_healing_caster_id,
            cure_wounds_caster_id=cure_wounds_caster_id,
        )
    if snapshot.combat_state.pending_reactions:
        return "instant damage spell reactions are not migrated"
    if snapshot.effect_states or snapshot.combat_state.concentration_chain:
        from dnd5e_engine.evaluation_concentration import concentration_support_failure

        return concentration_support_failure(snapshot, target_id, loader, composed=True)
    if any(a.trait_mechanics for a in snapshot.character_states):
        return "unreviewed spell damage/save trait"
    from dnd5e_engine.evaluation_saves import save_actor_failure

    if failure := healing_dependencies(
        snapshot, loader, target_id, allow_stowed_healing_potions=ordinary_spell
    ):
        return failure
    for actor in snapshot.character_states:
        if actor.granted_features is None:
            return "complete explicit feature repertoire is required for spell damage/saves"
        if failure := save_actor_failure(
            actor, loader, reviewed_identity=True, reviewed_equipment=True
        ):
            return failure
    return None


def healing_dependencies(
    snapshot: CombatSnapshot,
    loader: AssetLoader,
    target_id: str,
    *,
    allow_stowed_healing_potions: bool = False,
    lore_healing_caster_id: str | None = None,
    cure_wounds_caster_id: str | None = None,
) -> str | None:
    """Check shared invocation dependencies and optionally admit canonical stowed potions."""
    if failure := reaction_dependencies(snapshot, loader):
        return failure
    canonical = get_default_ruleset()
    potion_owners = (
        reviewed_healing_potion_owners(snapshot, loader, canonical)
        if allow_stowed_healing_potions
        else set()
    )

    def dependencies(actor: CharacterStateV2) -> str | None:
        """Check the complete rules dependency set for the enclosing operation."""
        actor_has_stowed_stock = actor.entity_id in potion_owners
        if failure := class_dependencies(
            actor,
            snapshot,
            loader,
            canonical,
            equipped=True,
            allow_stowed_healing_potions=actor_has_stowed_stock,
            reviewed_lore_bard=actor.entity_id == lore_healing_caster_id,
            reviewed_life_healing=actor.entity_id == cure_wounds_caster_id,
        ):
            return f"unreviewed spell component/equipment profile: {failure}"
        if not (actor.class_slug or actor.classes) and (
            actor.worn_armor or actor.shield_equipped or actor.other_hand_occupied
        ):
            return "unreviewed healing equipment profile"
        if any(not key.startswith("feature_use:") for key in actor.custom_counters):
            return "unreviewed healing counter"
        for slug in actor.carried_item_slugs:
            item = loader.get_item(slug)
            if (
                item is None
                or item.passive_effects
                or item.requires_attunement
                or (item.uses and not (actor_has_stowed_stock and slug == HEALING_POTION_SLUG))
            ):
                return "unreviewed healing equipment dependency"
        if actor.trait_mechanics and not (
            lore_healing_caster_id is None
            and actor.entity_id == target_id
            and actor.entity_type != "Character"
            and set(actor.trait_mechanics) == {MonsterTraitMechanic.SWARM}
        ):
            return "unreviewed healing or turn trait"
        return None

    return snapshot_support_failure(
        snapshot,
        actor_dependencies=dependencies,
        reviewed_reactions=True,
        reviewed_dying=cure_wounds_caster_id is not None,
    )
