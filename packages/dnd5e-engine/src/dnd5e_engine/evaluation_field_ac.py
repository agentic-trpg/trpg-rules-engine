"""Resolve a character's current Armor Class from fixed base and effect facts."""

from collections.abc import Mapping, Sequence

from dnd5e_srd_data.loader import AssetLoader
from dnd5e_srd_data.schema.item import Armor

from dnd5e_engine.evaluation_ability_effects import project_ability_scores
from dnd5e_engine.evaluation_effects import EffectState
from dnd5e_engine.evaluation_field_selection import selected_field_effects
from dnd5e_engine.evaluation_state import CharacterStateV2, CombatSnapshot
from dnd5e_engine.evaluation_wearables import protective_cloak_ac_bonus
from dnd5e_engine.reaction_effect_rules import effective_armor_class
from dnd5e_engine.rules.character import armor_class, defense_ac_bonus
from dnd5e_engine.rules.dice import ability_modifier


def current_armor_class(
    base: Mapping[str, int],
    effects: Sequence[EffectState],
    target_id: str,
    *,
    body_armor: Armor | None,
    shield: Armor | None,
    fighting_styles: Sequence[str] = (),
    worn_bonus: int = 0,
) -> int:
    """Apply a reviewed default armor formula and ongoing effects exactly once.

    The caller supplies the character's durable base AC and ability scores, exact
    bound armor assets, and one fixed target's already admitted applicable effect
    list. A Dexterity change requires the base AC to match the bound ordinary formula; otherwise
    the armor basis is unknown and the caller must refuse this projection.
    """
    selected = tuple(
        effect
        for effect in selected_field_effects(tuple(e for e in effects if e.target_id == target_id))
    )
    ordinary = base["ac"]
    if any(
        change.key == "system.abilities.dex.value"
        for effect in selected
        for change in effect.changes
    ):
        body_bonus = body_armor.magical_bonus if body_armor else 0
        shield_bonus = shield.base_ac if shield else 0
        defense = defense_ac_bonus(fighting_styles, wearing_armor=body_armor is not None)
        original = (
            armor_class(
                "default",
                {"dexterity": ability_modifier(base["dexterity"])},
                body_armor=body_armor,
                body_armor_bonus=body_bonus,
                shield_bonus=shield_bonus,
            )
            + defense
        )
        if original != ordinary:
            raise ValueError("base Armor Class differs from the reviewed bound formula")
        dexterity = project_ability_scores(base, selected, target_id)["dexterity"]
        ordinary = (
            armor_class(
                "default",
                {"dexterity": ability_modifier(dexterity)},
                body_armor=body_armor,
                body_armor_bonus=body_bonus,
                shield_bonus=shield_bonus,
            )
            + defense
        )
    return effective_armor_class(ordinary + worn_bonus, selected)


def snapshot_current_armor_class(
    actor: CharacterStateV2,
    snapshot: CombatSnapshot,
    loader: AssetLoader,
    *,
    target_effects: Sequence[EffectState] | None = None,
) -> int:
    """Resolve exact bound equipment and all ongoing AC facts from one fixed Snapshot.

    Existing Snapshot equipment admission validates identity, ownership and
    accessibility before this calculation. This resolver refuses a missing or
    wrongly typed armor definition rather than inferring an AC formula.
    """
    needed = {
        identity
        for identity in (
            actor.worn_armor_instance_id,
            actor.equipped_shield_instance_id,
            *actor.worn_item_instance_ids,
        )
        if identity is not None
    }
    entries = {
        entry.instance_id: entry
        for entry in snapshot.inventory_state.entries
        if entry.instance_id in needed
    }

    def armor(identity: str | None) -> Armor | None:
        """Resolve one required armor item from the fixed target inventory."""
        if identity is None:
            return None
        entry = entries.get(identity)
        item = loader.get_item(entry.item_slug) if entry is not None else None
        if not isinstance(item, Armor):
            raise TypeError("bound armor definition is missing")
        return item

    worn_bonus = 0
    for identity in actor.worn_item_instance_ids:
        entry = entries.get(identity)
        if entry is None:
            raise ValueError("bound wearable definition is missing")
        worn_bonus += protective_cloak_ac_bonus(
            loader.get_item(entry.item_slug),
            worn=True,
            attuned_to_wearer=entry.attuned_actor_id == actor.entity_id,
        )
    retained = {
        tuple(identity)
        for identities in snapshot.combat_state.reaction_effects_pending_expiry.values()
        for identity in identities
    }
    source_effects = snapshot.effect_states if target_effects is None else target_effects
    applicable = tuple(
        effect
        for effect in source_effects
        if not effect.disabled or (effect.target_id, effect.id, effect.origin) in retained
    )
    return current_armor_class(
        actor.model_dump(mode="python"),
        applicable,
        actor.entity_id,
        body_armor=armor(actor.worn_armor_instance_id),
        shield=armor(actor.equipped_shield_instance_id),
        fighting_styles=actor.fighting_styles,
        worn_bonus=worn_bonus,
    )
