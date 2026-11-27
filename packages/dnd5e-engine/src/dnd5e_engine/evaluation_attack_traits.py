"""Validate bound monster traits used by ordinary attack rolls."""

from dnd5e_srd_data.loader import AssetLoader
from dnd5e_srd_data.schema.monster import MonsterTraitMechanic

from dnd5e_engine.evaluation_state import CombatSnapshot

# Amphibious changes breathing, not the roll or this attack's damage. The two
# other reviewed clauses are evaluated from the fixed position and light facts.
_REVIEWED_ATTACK_TRAITS = frozenset(
    {
        MonsterTraitMechanic.AMPHIBIOUS,
        MonsterTraitMechanic.PACK_TACTICS,
        MonsterTraitMechanic.SUNLIGHT_SENSITIVITY,
    }
)


def attack_trait_support_failure(snapshot: CombatSnapshot, loader: AssetLoader) -> str | None:
    """Check each instance's exact trait projection against its bound stat block.

    An unknown or unreviewed special ability remains a dependency failure; an
    instance cannot gain or silently lose an attack trait by changing its
    supplied ``trait_mechanics`` list.
    """
    by_id = {actor.entity_id: actor for actor in snapshot.character_states}
    for entity_id, slug in snapshot.combat_state.monster_slug_by_entity.items():
        monster = loader.get_monster(slug)
        if monster is None:
            return "snapshot refers to an absent stat block"
        mechanics = []
        for ability in monster.special_abilities:
            if (
                ability.mechanic not in _REVIEWED_ATTACK_TRAITS
                or ability.activities
                or ability.recharge
                or ability.uses_per_day
            ):
                return "template passive mechanics are not migrated"
            mechanics.append(ability.mechanic)
        actor = by_id.get(entity_id)
        if (
            actor is None
            or len(mechanics) != len(set(mechanics))
            or len(actor.trait_mechanics) != len(set(actor.trait_mechanics))
            or set(actor.trait_mechanics) != set(mechanics)
        ):
            return "monster trait projection differs from bound stat block"
    for actor in snapshot.character_states:
        if (
            actor.trait_mechanics
            and actor.entity_id not in snapshot.combat_state.monster_slug_by_entity
        ):
            return "unbound actor trait mechanics are not migrated"
    return None
