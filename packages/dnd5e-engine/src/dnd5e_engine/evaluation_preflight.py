"""Conservative admission and shared, read-only legality for basic attacks."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, get_args

from dnd5e_srd_data.loader import AssetLoader
from dnd5e_srd_data.schema.common import ActivationBlock, AttackActivity, DamageScalingBlock, Range
from dnd5e_srd_data.schema.item import Weapon, WeaponProperty
from dnd5e_srd_data.schema.monster import MonsterActionKind

from dnd5e_engine import attack_rules
from dnd5e_engine.action_economy_rules import action_economy_gate_failure
from dnd5e_engine.action_policy import available_grant
from dnd5e_engine.activities.dice import validate_expression
from dnd5e_engine.evaluation_actor import combatant
from dnd5e_engine.evaluation_contracts import CombatIntentPayload, PreflightChoice, RuleError
from dnd5e_engine.evaluation_death import (
    death_consistency,
    reviewed_terminal_unconscious,
    turn_lifecycle_support_failure,
)
from dnd5e_engine.evaluation_effects import EffectState
from dnd5e_engine.evaluation_field_ac import snapshot_current_armor_class
from dnd5e_engine.evaluation_reaction_state import OpportunityAttackState, OpportunityDeclineState
from dnd5e_engine.evaluation_ruleset import get_default_ruleset
from dnd5e_engine.evaluation_state import CharacterStateV2, CombatSnapshot, CombatState
from dnd5e_engine.events import AttackFailed, CastFailed, DamageType
from dnd5e_engine.intents import IntentRejectedError
from dnd5e_engine.spatial import GridTopology, cover_bonus, parse_cell
from dnd5e_engine.specs import GridScene
from dnd5e_engine.types.combat import Combatant

_AttackProfile = Literal["ordinary", "shield", "concentration", "held_target", "haste"]


@dataclass(frozen=True)
class AttackAdmission:
    """Retain validated attack inputs before payment and RNG consumption."""

    status: Literal["accepted", "rejected", "needs_choice", "unsupported"]
    error: RuleError | None = None
    choice: PreflightChoice | None = None
    plan: AttackPlan | EmptyAttackPlan | None = None


@dataclass(frozen=True)
class AttackPlan:
    """Group admitted attack inputs with their execution/payment plan."""

    actor: Combatant
    target: Combatant
    weapon: Weapon | None
    activity: AttackActivity
    distance_ft: int | None
    range_bands_ft: tuple[int, int] | None
    effect_profile: _AttackProfile
    target_walk_bonus: int
    target_ac_floor: int | None = None
    action_grant: EffectState | None = None
    participants: tuple[Combatant, ...] = field(kw_only=True)
    cover: Literal["none", "half", "three_quarters"] = field(default="none", kw_only=True)

    @property
    def cover_ac_bonus(self) -> int:
        """Return the single AC bonus from this attack's admitted cover."""
        return cover_bonus(self.cover)

    @property
    def range_band(self) -> Literal["melee", "normal", "long"]:
        """Name the admitted range band for downstream attack rules."""
        if self.activity.attack.type.value != "ranged":
            return "melee"
        if self.range_bands_ft is None:
            return "normal"
        return (
            "long"
            if self.distance_ft is not None and self.distance_ft > self.range_bands_ft[0]
            else "normal"
        )


@dataclass(frozen=True)
class EmptyAttackPlan:
    """An admitted empty-cell attack with its geometry, source and payment."""

    actor: Combatant
    weapon: Weapon | None
    activity: AttackActivity
    target_cell: str
    distance_ft: int
    range_bands_ft: tuple[int, int] | None
    participants: tuple[Combatant, ...]
    action_grant: EffectState | None

    @property
    def range_band(self) -> Literal["melee", "normal", "long"]:
        """Name the range band without requiring target or attack dice facts."""
        if self.activity.attack.type.value != "ranged":
            return "melee"
        if self.range_bands_ft is None:
            return "normal"
        return "long" if self.distance_ft > self.range_bands_ft[0] else "normal"


def refused(status: Literal["rejected", "unsupported"], code: str, reason: str) -> AttackAdmission:
    """Build a preflight refusal from the supplied failure code and reason."""
    return AttackAdmission(status=status, error=RuleError(code=code, reason=reason))


def snapshot_support_failure(
    snapshot: CombatSnapshot,
    *,
    turn_lifecycle: bool = False,
    movement: bool = False,
    allow_difficult_terrain: bool = False,
    attack_geometry: bool = False,
    allow_authored_cover: bool = False,
    actor_dependencies: Callable[[CharacterStateV2], str | None] | None = None,
    reviewed_reactions: bool = False,
    reviewed_effects: bool = False,
    reviewed_sap: bool = False,
    reviewed_conditions: bool = False,
    reviewed_world_effects: bool = False,
    reviewed_region_conditions: bool = False,
    reviewed_closure: bool = False,
    reviewed_dying: bool = False,
    reviewed_linked_hold_conditions: bool = False,
    reviewed_turn_incapacity: bool = False,
    reviewed_fear_presence: bool = False,
    reviewed_exhaustion: bool = False,
    durable_conditions_loader: AssetLoader | None = None,
) -> str | None:
    """Return a reason when snapshot mechanics exceed the supported operation profile.

    Movement evaluates terrain costs. Ordinary attacks can admit terrain and
    fixed projected sunlight as independent inputs without enabling movement
    geometry or unrelated dynamic lighting.
    Authored cover can be carried through a neutral phase once its cells are
    validated; it does not enable walls, blocked cells or difficult terrain.
    Closure can admit reviewed implied life conditions of dead or dying Characters.
    A composed profile may independently validate a dying character's conditions.
    """
    state = snapshot.combat_state
    failure = death_consistency(snapshot, allow_dying=turn_lifecycle or reviewed_dying)
    if (
        failure is None
        and (turn_lifecycle or reviewed_dying)
        and not reviewed_linked_hold_conditions
    ):
        failure = turn_lifecycle_support_failure(
            snapshot,
            reviewed_region_conditions=reviewed_region_conditions,
            reviewed_fear_presence=reviewed_fear_presence,
            reviewed_turn_incapacity=reviewed_turn_incapacity,
            reviewed_exhaustion=reviewed_exhaustion,
            durable_conditions_loader=durable_conditions_loader,
        )
    if failure:
        return failure
    # Full dependencies remain in the DTO, even when this slice cannot execute them.
    unsupported = (
        snapshot.effect_states
        if not (reviewed_effects or reviewed_world_effects or reviewed_region_conditions)
        else (),
        state.timed_activities.pending,
        state.persistent_areas.areas,
        state.persistent_areas.next_turn_start_effects,
        state.combat_objects.objects,
        state.concentration_chain if not reviewed_effects else (),
        state.concentration_rounds_remaining if not reviewed_effects else (),
        state.conditions_by_effect if not (reviewed_effects or reviewed_region_conditions) else (),
        state.effect_lifecycles if not reviewed_effects else (),
        state.pending_reactions if not reviewed_reactions else (),
        state.active_reaction_responses,
        state.rider_uses,
        state.reaction_effects_pending_expiry,
        state.help_grants,
        state.help_check_grants,
        state.hidden_entities,
        state.vex_grants,
        state.rage_bonus_extensions,
        state.sap_marks if not reviewed_sap else (),
        state.slow_marks,
        state.legendary_windows_used,
        state.legendary_resistance_armed,
        state.constructs,
        state.transforms,
        state.summons,
        state.summon_counts,
        state.departed_actor_id,
        any(state.monster_action_uses_by_entity.values()),
    )
    if any(unsupported):
        return "complex effects, reactions, timing or sidecar state are not migrated"
    if state.party_ids | state.encounter_ids != set(state.initiative_ids):
        return "every actor requires an explicit combat side"
    grid = snapshot.scene_state.grid
    if (
        (grid.blocked_cells and not (movement or attack_geometry))
        or (grid.wall_segments and not (movement or attack_geometry))
        or (grid.cover_cells and not (attack_geometry or allow_authored_cover))
        or (grid.difficult_terrain_cells and not (movement or allow_difficult_terrain))
        or grid.lighting
        or grid.obscurement_cells
        or grid.default_lighting != "bright"
        or (grid.sunlight and not (attack_geometry or turn_lifecycle))
        or (grid.sunlight_overrides and not (attack_geometry or turn_lifecycle))
        or grid.magical_darkness_cells
    ):
        return "only a plain, brightly lit grid is admitted"
    # Static cover is inert during neutral turn/foundation checks, but those
    # checks must retain valid geometry for a later attack to adjudicate.
    for cell in grid.cover_cells:
        try:
            col, row = parse_cell(cell)
        except ValueError:
            return "cover cells must be canonical cells within the supplied grid"
        if cell != f"{col},{row}" or not (0 <= col < grid.width and 0 <= row < grid.height):
            return "cover cells must be canonical cells within the supplied grid"
    for cell in state.actor_zone.values():
        col, row = parse_cell(cell)
        if cell != f"{col},{row}" or not (0 <= col < grid.width and 0 <= row < grid.height):
            return "actor positions must be canonical cells within the supplied grid"
    for actor in snapshot.character_states:
        if actor_dependencies and (failure := actor_dependencies(actor)):
            return failure
        if actor_dependencies is None and actor.weapon_mastery_slugs:
            return "trained weapon mastery execution is not migrated"
        if (
            (
                any(
                    not (reviewed_exhaustion and condition.condition == "exhaustion")
                    for condition in actor.conditions
                )
                and not turn_lifecycle
                and not reviewed_effects
                and not reviewed_conditions
                and not reviewed_region_conditions
                and not (reviewed_dying and actor.entity_id not in state.dead_ids)
                and not (
                    reviewed_closure
                    and reviewed_terminal_unconscious(
                        actor, state.dead_ids, reviewed_exhaustion=reviewed_exhaustion
                    )
                )
            )
            or (actor.concentration_effect_id and not reviewed_effects)
            or (
                actor_dependencies is None
                and (
                    actor.trait_mechanics
                    or actor.class_slug
                    or actor.classes
                    or actor.subclass_slug
                    or actor.species_slug
                    or actor.granted_features
                    or actor.fighting_styles
                )
            )
            or actor.legendary_actions_max
            or actor.legendary_resistances_max
            or actor.extra_actions_remaining
            or actor.flurry_strikes_remaining
            or actor.attacks_remaining > 1
            or actor.light_weapon_swing_slug
            or actor.restricted_light_weapon_swing_slug
            or actor.action_grants_spent
            or actor.action_grant_groups_spent
        ):
            return "actor effects, features or extended attack budgets are not migrated"
    return None


def activity_support_failure(
    activity: AttackActivity, *, stat_block: bool = False, weapon: Weapon | None = None
) -> str | None:
    """Check the typed activity and its required mechanical dependencies."""
    basic = AttackActivity(id=activity.id, activation=ActivationBlock(type="action", value=1))
    metadata = {"id", "name", "img", "sort", "description", "activation", "duration", "target"}
    if stat_block or weapon is not None:
        metadata.update(("attack", "damage", "range"))
    if any(
        getattr(activity, name) != getattr(basic, name)
        for name in type(activity).model_fields
        if name not in metadata
    ):
        return "only one ordinary weapon AttackActivity without additional mechanics is admitted"
    if activity.activation.value not in (None, 1) or activity.activation != ActivationBlock(
        type="action", value=activity.activation.value
    ):
        return "attack requires an ordinary Action activation"
    if (
        activity.duration.value not in (None, "")
        or activity.duration.model_copy(update={"value": None}) != basic.duration
    ):
        return "non-instant activity duration is not migrated"
    target = activity.target
    if target.affects.count not in ("", "1") or target.affects.type not in ("", "creature"):
        return "multi-target or non-creature attack is not migrated"
    normalized = target.model_copy(
        update={
            "prompt": basic.target.prompt,
            "template": target.template.model_copy(update={"units": basic.target.template.units})
            if weapon is not None and target.template.units == "" and not target.template.type
            else target.template,
            "affects": target.affects.model_copy(
                update={"count": basic.target.affects.count, "type": basic.target.affects.type}
            ),
        }
    )
    if normalized != basic.target:
        return "target templates, filters or choices are not migrated"
    if stat_block:
        return _stat_activity_failure(activity)
    return _weapon_activity_failure(activity, weapon) if weapon is not None else None


def _weapon_activity_failure(activity: AttackActivity, weapon: Weapon) -> str | None:
    """Check the supported weapon activity shape and dependencies."""
    attack, damage, reach = activity.attack, activity.damage, activity.range
    category = "ranged" if weapon.weapon_category.endswith("ranged") else "melee"
    bands = attack_rules.weapon_attack_range_ft(weapon)
    if (
        attack.type.value not in ("", category)
        or attack.type.classification not in ("", "weapon")
        or attack.ability
        or attack.bonus
        or attack.flat
        or attack.critical.threshold not in (None, 20)
        or damage.parts
        or not damage.include_base
        or damage.critical.bonus
    ):
        return "weapon activity must use its ordinary base attack and damage"
    if (
        reach.special
        or reach.override
        or (
            (reach.value or reach.units not in ("", "self"))
            and (bands is None or reach.units != "ft" or reach.value != str(bands[0]))
        )
    ):
        return "weapon activity range must agree with the shared weapon range"
    return None


def _stat_activity_failure(activity: AttackActivity) -> str | None:
    """Check the supported stat-block activity shape and dependencies."""
    attack, damage, reach = activity.attack, activity.damage, activity.range
    if (
        attack.type.value not in ("melee", "ranged")
        or attack.type.classification != "weapon"
        or attack.ability not in ("", "str", "dex", "con", "int", "wis", "cha")
        or attack.critical.threshold not in (None, 20)
        or (attack.bonus and re.fullmatch(r"-?[0-9]+", attack.bonus) is None)
    ):
        return "stat-block attack requires explicit weapon attack mechanics and numeric bonus"
    if (
        reach.units != "ft"
        or not reach.value
        or not reach.value.isdigit()
        or int(reach.value) <= 0
        or reach.special
        or reach.override
    ):
        return "stat-block attack requires explicit positive range in feet"
    # No Weapon is supplied on this path. include_base has no operand; all
    # actual stat-block damage must be present in the typed activity parts.
    if damage.critical.bonus or not damage.parts:
        return "stat-block damage requires explicit ordinary damage parts"
    for part in damage.parts:
        if (
            part.custom.enabled
            or part.custom.formula
            or part.scaling != DamageScalingBlock()
            or part.number is None
            or part.number <= 0
            or part.denomination not in (4, 6, 8, 10, 12)
            or len(part.types) != 1
            or part.types[0] not in get_args(DamageType)
            or (part.bonus and re.fullmatch(r"-?[0-9]+", part.bonus) is None)
        ):
            return "stat-block damage scaling, custom formulas or unknown types are not migrated"
    return None


def template_support_failure(snapshot: CombatSnapshot, loader: AssetLoader) -> str | None:
    """Check bound action templates and reviewed attack trait projections."""
    from dnd5e_engine.evaluation_attack_traits import attack_trait_support_failure

    if failure := attack_trait_support_failure(snapshot, loader):
        return failure
    for slug in snapshot.combat_state.monster_slug_by_entity.values():
        monster = loader.get_monster(slug)
        if monster is None:
            return "snapshot refers to an absent stat block"
        if (
            monster.legendary_actions
            or monster.lair_actions
            or monster.legendary_action_uses
            or monster.legendary_resistance_uses
            or monster.spellcasting_ability
        ):
            return "template passive, legendary or spellcasting mechanics are not migrated"
        if len({action.slug for action in monster.actions}) != len(monster.actions):
            return "ambiguous canonical stat-block action identity"
        if any(action.recharge or action.uses_per_day for action in monster.actions):
            return "template recharge and limited-use turn lifecycle is not migrated"
    return None


def stat_block_admission(
    snapshot: CombatSnapshot, current: Combatant, intent: CombatIntentPayload, loader: AssetLoader
) -> tuple[AttackActivity | None, Range | None, AttackAdmission | None]:
    """Return the selected attack and typed item range, or a refusal."""
    if (
        current.entity_type not in ("Monster", "NPC")
        or current.entity_id not in snapshot.combat_state.encounter_ids
        or intent.weapon_id
    ):
        return (
            None,
            None,
            refused(
                "rejected",
                "action_unavailable",
                "stat-block attack requires a bound NPC and one action reference",
            ),
        )
    slug = snapshot.combat_state.monster_slug_by_entity.get(current.entity_id)
    monster = loader.get_monster(slug) if slug else None
    action = (
        next((a for a in monster.actions if a.slug == intent.stat_block_action_id), None)
        if monster
        else None
    )
    if action is None:
        return (
            None,
            None,
            refused(
                "rejected",
                "action_unavailable",
                "action ID is absent from the actor's bound stat block",
            ),
        )
    # This reserved legacy action dispatch invokes prose-based multiattack planning.
    # Keep it outside the explicit typed subset even if a malformed asset adds an attack.
    if (
        action.slug == "multiattack"
        or action.kind != MonsterActionKind.ACTION
        or action.legendary_cost
        or action.mechanic
        or len(action.activities) != 1
        or not isinstance(action.activities[0], AttackActivity)
    ):
        return (
            None,
            None,
            refused(
                "unsupported",
                "action.capability",
                "only one typed ordinary NPC attack activity is migrated",
            ),
        )
    activity = action.activities[0]
    support = activity_support_failure(activity, stat_block=True)
    if support:
        return None, None, refused("unsupported", "activity.capability", support)
    # SRD 5.2.1 p. 261 uses Dexterity for this Scimitar. The canonical
    # activity leaves its ability blank, so carry the reviewed ability into
    # the resolver while keeping attack and damage magnitudes bound to the actor.
    if (
        slug == "bandit"
        and action.slug == "scimitar"
        and not activity.attack.ability
        and monster == get_default_ruleset().get_monster(slug)
    ):
        activity = activity.model_copy(
            update={"attack": activity.attack.model_copy(update={"ability": "dex"})}
        )
    return activity, action.range, None


def stat_block_range_bands(
    activity: AttackActivity,
    item_range: Range | None,
) -> tuple[tuple[int, int] | None, AttackAdmission | None]:
    """Resolve an embedded action item's two bands without changing attack dice.

    If its item range is absent, retain the activity's single range. If present,
    it must agree with the attack activity before affecting admission and rolls.
    """
    if item_range is None:
        return None, None
    if (
        item_range.kind != "ranged"
        or item_range.units != "ft"
        or item_range.value is None
        or activity.attack.type.value != "ranged"
        or activity.range.units != "ft"
        or activity.range.value != str(item_range.value)
        or (item_range.long is not None and item_range.long < item_range.value)
    ):
        return None, refused(
            "unsupported",
            "range.capability",
            "NPC item range disagrees with the typed attack",
        )
    return (item_range.value, item_range.long or item_range.value), None


def attack_range_for_plan(
    current: Combatant,
    stat_block_activity: AttackActivity | None,
    stat_block_item_range: Range | None,
    weapon: Weapon | None,
) -> tuple[AttackActivity, tuple[int, int] | None, int | None, AttackAdmission | None]:
    """Select the typed attack and its validated normal and maximum range."""
    if stat_block_activity is not None:
        bands, failure = stat_block_range_bands(stat_block_activity, stat_block_item_range)
        maximum = (
            bands[1]
            if bands
            else attack_rules.monster_attack_range_ft([stat_block_activity], current.melee_reach_ft)
        )
        return stat_block_activity, bands, maximum, failure
    assert weapon is not None
    activity = (
        weapon.activities[0]
        if weapon.activities
        else attack_rules.synthesize_attack_from_weapon(weapon)
    )
    assert isinstance(activity, AttackActivity)
    bands = attack_rules.weapon_attack_range_ft(weapon)
    return activity, bands, bands[1] if bands else None, None


def weapon_admission(
    current: Combatant,
    intent: CombatIntentPayload,
    loader: AssetLoader,
    *,
    common_weapons: bool = False,
) -> AttackAdmission | None:
    """Validate and prepare an admitted weapon attack."""
    if not intent.weapon_id:
        known = tuple(slug for slug in current.carried_item_slugs if loader.get_weapon(slug))
        choices = tuple(
            slug
            for slug in known
            if weapon_admission(
                current,
                intent.model_copy(update={"weapon_id": slug}),
                loader,
                common_weapons=common_weapons,
            )
            is None
        )
        if choices:
            return AttackAdmission(
                status="needs_choice",
                choice=PreflightChoice(
                    kind="attack.weapon",
                    actor_id=current.entity_id,
                    allowed_weapon_ids=tuple(dict.fromkeys(choices)),
                ),
            )
        if known:
            return refused(
                "unsupported",
                "weapon.capability",
                "no carried weapon is admitted by this evaluator",
            )
        return refused(
            "rejected", "action_unavailable", "no explicit weapon or carried weapon choice"
        )
    weapon = loader.get_weapon(intent.weapon_id)
    if weapon is None or weapon.slug not in current.carried_item_slugs:
        return refused(
            "rejected", "action_unavailable", "weapon is absent from actor's supplied equipment"
        )
    if attack_rules.weapon_attack_range_ft(weapon) is None:
        return refused(
            "unsupported", "range.capability", "weapon requires an explicit range in feet"
        )
    admitted_properties = (
        {
            WeaponProperty.FINESSE,
            WeaponProperty.VERSATILE,
            WeaponProperty.TWO_HANDED,
            WeaponProperty.REACH,
            WeaponProperty.HEAVY,
        }
        if common_weapons
        else set()
    )
    if (
        not weapon.properties <= admitted_properties
        or (weapon.mastery and not common_weapons)
        or weapon.passive_effects
        or weapon.uses
        or weapon.requires_attunement
    ):
        return refused(
            "unsupported",
            "weapon.capability",
            "weapon properties, mastery, effects or uses need migration",
        )
    if common_weapons:
        if (
            current.weapon_mastery_slugs is None
            or current.weapon_grip is None
            or current.other_hand_occupied is None
        ):
            return refused(
                "unsupported",
                "equipment.capability",
                "common weapons require explicit equipment and mastery dependencies",
            )
        if current.weapon_in_hands != weapon.slug:
            return refused(
                "rejected", "weapon_not_held", "the attack weapon must be the supplied held weapon"
            )
        two_handed = current.weapon_grip == "two_handed"
        if (
            intent.two_handed != two_handed
            or (WeaponProperty.TWO_HANDED in weapon.properties and not two_handed)
            or (two_handed and current.other_hand_occupied)
        ):
            return refused(
                "rejected",
                "weapon_grip",
                "intent and required grip disagree with authoritative equipment",
            )
    activities = weapon.activities or [attack_rules.synthesize_attack_from_weapon(weapon)]
    if len(activities) != 1 or not isinstance(activities[0], AttackActivity):
        return refused(
            "unsupported",
            "activity.capability",
            "attack must resolve exactly one typed AttackActivity",
        )
    support = activity_support_failure(activities[0], weapon=weapon if common_weapons else None)
    if support:
        return refused("unsupported", "activity.capability", support)
    if not weapon.damage_parts or any(
        part.damage_type not in get_args(DamageType) for part in weapon.damage_parts
    ):
        return refused(
            "unsupported", "damage.capability", "attack requires known typed damage parts"
        )
    for part in weapon.damage_parts:
        validate_expression(part.dice)
    if WeaponProperty.VERSATILE in weapon.properties:
        if weapon.versatile_damage is None or weapon.versatile_damage.damage_type not in get_args(
            DamageType
        ):
            return refused(
                "unsupported",
                "damage.capability",
                "Versatile requires explicit typed alternate damage",
            )
        validate_expression(weapon.versatile_damage.dice)
    return None


def _partition_world_spell_effects(
    effects: list[EffectState], loader: AssetLoader
) -> tuple[list[EffectState], dict[str, tuple[int, int | None]]]:
    """Validate elapsed world effects and retain other effects for their own rule readers.

    The existing world projection owns combat movement and Armor Class. Its
    passive change vocabulary distinguishes these applications from save
    dice even when both carry an elapsed clock. Neither family may silently
    suppress an unreviewed effect.
    """
    from dnd5e_engine.evaluation_world_effect import verify_duration_overlay_application
    from dnd5e_engine.evaluation_world_spell_modifiers import world_spell_combat_modifiers

    world_effects: list[EffectState] = []
    remaining: list[EffectState] = []
    for effect in effects:
        if effect.changes and not any(
            change.key == "system.bonuses.abilities.save" for change in effect.changes
        ):
            if effect.duration.until_long_rest or effect.duration.overlay_fixed:
                verify_duration_overlay_application(effect, loader)
            world_effects.append(effect)
        else:
            remaining.append(effect)
    return remaining, world_spell_combat_modifiers(world_effects)


def _attack_dependencies(
    snapshot: CombatSnapshot,
    intent: CombatIntentPayload,
    loader: AssetLoader,
) -> tuple[_AttackProfile, int, int | None, str | None]:
    """Validate an attack profile and project its target's admitted elapsed modifiers."""
    from dnd5e_engine.evaluation_class_dependencies import operation_dependencies
    from dnd5e_engine.evaluation_haste import has_haste_effects, haste_support_failure
    from dnd5e_engine.evaluation_region_effect import supports_fixed_combat_regions
    from dnd5e_engine.evaluation_shield import has_shield, shield_support_failure

    state = snapshot.combat_state
    current_snapshot = snapshot.snapshot_schema_version == "engine-snapshot/20"
    target_walk_bonus = 0
    target_ac_floor = None
    reviewed_world_effects = False
    if current_snapshot and any(
        effect.id == "effect:warded" and not effect.disabled for effect in snapshot.effect_states
    ):
        from dnd5e_engine.evaluation_beacon import is_reviewed_beacon_effect
        from dnd5e_engine.evaluation_pre_attack import is_sanctuary_application
        from dnd5e_engine.evaluation_saves import project_save_bonus_dice

        wards = [
            effect
            for effect in snapshot.effect_states
            if effect.id == "effect:warded" and not effect.disabled
        ]
        if any(not is_sanctuary_application(effect, loader) for effect in wards):
            return "ordinary", 0, None, "Sanctuary application differs from bound rule"
        without_wards = snapshot.model_copy(
            update={"effect_states": tuple(e for e in snapshot.effect_states if e not in wards)}
        )
        if has_haste_effects(without_wards) or state.concentration_chain:
            unwarded_profile, walk_bonus, ac_floor, failure = _attack_dependencies(
                without_wards, intent, loader
            )
            if failure is None and unwarded_profile in {"haste", "concentration", "held_target"}:
                return unwarded_profile, walk_bonus, ac_floor, None
        # RUO101-T01: specialized graphs that fail their own projected owner
        # admission (notably Shield's one-effect response graph) remain blocked.
        other_effects = [
            effect
            for effect in snapshot.effect_states
            if not effect.disabled
            and effect not in wards
            and not is_reviewed_beacon_effect(effect, loader)
        ]
        try:
            save_dice_effects, world_modifiers = _partition_world_spell_effects(
                other_effects, loader
            )
            project_save_bonus_dice(save_dice_effects, loader)
        except ValueError as error:
            return "ordinary", 0, None, str(error)
        target_walk_bonus, target_ac_floor = world_modifiers.get(intent.target_id or "", (0, None))
        return (
            "ordinary",
            target_walk_bonus,
            target_ac_floor,
            operation_dependencies(
                snapshot,
                loader,
                attack=True,
                reviewed_sap=True,
                reviewed_fear_presence=True,
                reviewed_turn_incapacity=True,
                reviewed_dying=True,
                allow_difficult_terrain=True,
                reviewed_effects=True,
            ),
        )
    if current_snapshot and has_haste_effects(snapshot):
        return "haste", 0, None, haste_support_failure(snapshot, loader, attack=True)
    reviewed_regions = supports_fixed_combat_regions(snapshot, loader)
    if (
        not reviewed_regions
        and current_snapshot
        and snapshot.effect_states
        and all(
            effect.duration.seconds is not None or effect.duration.until_long_rest
            for effect in snapshot.effect_states
        )
        and not state.concentration_chain
    ):
        # Elapsed-time effects can share a display-derived identity with Shield.
        from dnd5e_engine.evaluation_world_effect import verify_duration_overlay_application
        from dnd5e_engine.evaluation_world_spell_modifiers import world_spell_combat_modifiers

        try:
            for effect in snapshot.effect_states:
                if effect.duration.until_long_rest or effect.duration.overlay_fixed:
                    verify_duration_overlay_application(effect, loader)
            modifiers = world_spell_combat_modifiers(snapshot.effect_states)
        except ValueError as error:
            return "ordinary", 0, None, str(error)
        reviewed_world_effects = True
        target_walk_bonus, target_ac_floor = modifiers.get(intent.target_id or "", (0, None))
    elif not reviewed_regions and has_shield(snapshot):
        return "shield", 0, None, shield_support_failure(snapshot, loader)
    elif not reviewed_regions and (snapshot.effect_states or state.concentration_chain):
        from dnd5e_engine.evaluation_concentration import concentration_support_failure

        profile: _AttackProfile = "concentration"
        concentration_source = intent.target_id or ""
        if (
            current_snapshot
            and intent.stat_block_action_id is None
            and len(state.concentration_chain) == len(snapshot.effect_states) == 1
        ):
            source, chain = next(iter(state.concentration_chain.items()))
            if source != intent.target_id and len(chain) == 1 and chain[0][0] == intent.target_id:
                concentration_source = source
                profile = "held_target"
        support = concentration_support_failure(
            snapshot,
            concentration_source,
            loader,
            composed=True,
        )
        return profile, 0, None, support
    return (
        "ordinary",
        target_walk_bonus,
        target_ac_floor,
        operation_dependencies(
            snapshot,
            loader,
            attack=True,
            reviewed_reactions=bool(snapshot.combat_state.pending_reactions)
            and all(
                isinstance(pending, (OpportunityAttackState, OpportunityDeclineState))
                for pending in snapshot.combat_state.pending_reactions
            ),
            reviewed_sap=True,
            reviewed_fear_presence=True,
            reviewed_turn_incapacity=True,
            reviewed_dying=True,
            allow_difficult_terrain=True,
            reviewed_world_effects=reviewed_world_effects,
            reviewed_region_conditions=reviewed_regions,
        ),
    )


def attack_position_occupants(state: CombatState, actor_id: str, cell: str) -> tuple[str, ...]:
    """Read the other occupants of an attack's aim cell from the fixed combat state."""
    return tuple(
        entity_id
        for entity_id, position in state.actor_zone.items()
        if position == cell and entity_id != actor_id
    )


def _attack_economy_refusal(
    actor: Combatant, intent: CombatIntentPayload, action_grant: EffectState | None
) -> AttackAdmission | None:
    """Apply the shared action gate using the request's already validated funding."""
    try:
        failure = action_economy_gate_failure(
            actor,
            intent,
            is_bonus_action=False,
            is_reaction_cast=False,
            extra_action=action_grant is not None,
        )
    except IntentRejectedError as error:
        return refused("rejected", error.reason, str(error))
    if failure is None:
        return None
    if not isinstance(failure, (AttackFailed, CastFailed)):
        raise TypeError("unexpected ordinary attack economy refusal")
    return refused("rejected", str(failure.reason), "shared action economy refused the intent")


def _empty_position_admission(
    snapshot: CombatSnapshot,
    actor: Combatant,
    intent: CombatIntentPayload,
    weapon: Weapon | None,
    stat_block_activity: AttackActivity | None,
    stat_block_item_range: Range | None,
    actors: dict[str, Combatant],
    *,
    action_grant: EffectState | None,
) -> AttackAdmission:
    """Admit a canonical aim cell and retain the validated attack funding."""
    cell = intent.target_cell
    if cell is None:
        raise ValueError("empty-position admission requires an aim cell")
    grid = snapshot.scene_state.grid
    col, row = parse_cell(cell)
    if cell != f"{col},{row}" or not (0 <= col < grid.width and 0 <= row < grid.height):
        return refused("rejected", "target_cell_invalid", "aim cell is outside the scene")
    if refusal := _attack_economy_refusal(actor, intent, action_grant):
        return refusal
    activity, range_bands, maximum, range_failure = attack_range_for_plan(
        actor, stat_block_activity, stat_block_item_range, weapon
    )
    if range_failure is not None:
        return range_failure
    topology = GridTopology(GridScene.model_validate(grid.model_dump()))
    origin = snapshot.combat_state.actor_zone.get(actor.entity_id)
    if origin is None:
        return refused("unsupported", "attack.position", "attacker position is unknown")
    distance = topology.distance_ft(origin, cell)
    if distance is None or (
        maximum is not None and not topology.within_range(origin, cell, maximum)
    ):
        return refused("rejected", "out_of_range", "aim cell exceeds attack reach or range")
    if not topology.has_line_of_sight(origin, cell):
        return refused("rejected", "total_cover", "aim cell is blocked from the attacker")
    cover = topology.cover_between(
        origin,
        cell,
        occupied_cells=(
            position
            for entity_id, position in snapshot.combat_state.actor_zone.items()
            if entity_id != actor.entity_id
        ),
    )
    if cover == "total":
        return refused("rejected", "total_cover", "aim cell has total cover")
    return AttackAdmission(
        status="accepted",
        plan=EmptyAttackPlan(
            actor,
            weapon,
            activity,
            cell,
            distance,
            range_bands,
            tuple(actors.values()),
            action_grant=action_grant,
        ),
    )


def prepare_attack(  # noqa: C901 - one bounded admission path combines source, economy and geometry
    snapshot: CombatSnapshot,
    actor_id: str,
    intent: CombatIntentPayload,
    loader: AssetLoader,
    *,
    common_weapons: bool = False,
    position_only: bool = False,
) -> AttackAdmission:
    """Prepare attack qualification, target, payment and resolution inputs before RNG use."""
    profile, target_walk_bonus, target_ac_floor, support = _attack_dependencies(
        snapshot, intent, loader
    )
    if support:
        return refused("unsupported", "snapshot.capability", support)
    support = template_support_failure(snapshot, loader)
    if support:
        return refused("unsupported", "template.capability", support)
    state = snapshot.combat_state
    if state.ended:
        return refused("rejected", "combat_ended", "combat is ended")
    effects_by_target: dict[str, list[EffectState]] = {}
    for effect in snapshot.effect_states:
        effects_by_target.setdefault(effect.target_id, []).append(effect)
    actors = {
        a.entity_id: combatant(a, effects_by_target.get(a.entity_id, []))
        for a in snapshot.character_states
    }
    if actor_id not in state.initiative_ids:
        return refused("rejected", "actor_not_in_initiative", "actor is absent from initiative")
    if state.initiative_ids[state.current_turn_index] != actor_id:
        return refused("rejected", "not_actor_turn", "actor does not own this turn")
    current = actors[actor_id]
    instance_protocol = snapshot.snapshot_schema_version in (
        "engine-snapshot/18",
        "engine-snapshot/19",
        "engine-snapshot/20",
    )
    basic = CombatIntentPayload(intent_type="attack")
    allowed = {"intent_type", "source_id", "weapon_id", "target_id", "stat_block_action_id"}
    if instance_protocol:
        allowed.remove("weapon_id")
        allowed.add("weapon_instance_id")
    if common_weapons:
        allowed.add("two_handed")
    allowed.add("target_cell")
    if intent.intent_type != "attack" or any(
        getattr(intent, name) != getattr(basic, name)
        for name in type(intent).model_fields
        if name not in allowed and (name != "action_grant" or profile != "haste")
    ):
        return refused(
            "unsupported", "intent.capability", "only a single ordinary Attack is admitted"
        )
    grant = None
    if intent.action_grant is not None:
        grant_effect = next(
            (
                effect
                for effect in snapshot.effect_states
                if (effect.id, effect.origin) == intent.action_grant
            ),
            None,
        )
        if (
            intent.stat_block_action_id is not None
            or grant_effect is None
            or not available_grant(current, grant_effect, "attack")
        ):
            return refused("rejected", "action_restricted", "invalid or spent Haste Attack grant")
        grant = grant_effect
    stat_block_activity = None
    stat_block_item_range = None
    if intent.stat_block_action_id is not None:
        if intent.weapon_instance_id is not None:
            return refused("rejected", "action_unavailable", "supply one attack source")
        stat_block_activity, stat_block_item_range, input_admission = stat_block_admission(
            snapshot, current, intent, loader
        )
        weapon = None
    else:
        weapon_intent = intent
        held = None
        if instance_protocol:
            actor_state = next(
                actor for actor in snapshot.character_states if actor.entity_id == actor_id
            )
            held = actor_state.held_weapon_instance_id
            if held is None or intent.weapon_instance_id not in (None, held):
                return refused(
                    "rejected", "weapon_not_held", "select the current held weapon instance"
                )
            # Snapshot validation ties this type to the exact owned, accessible instance.
            weapon_intent = intent.model_copy(update={"weapon_id": actor_state.weapon_in_hands})
        input_admission = weapon_admission(
            current, weapon_intent, loader, common_weapons=common_weapons
        )
        if input_admission is None and held is not None and intent.weapon_instance_id is None:
            return AttackAdmission(
                status="needs_choice",
                choice=PreflightChoice(
                    kind="attack.weapon", actor_id=actor_id, allowed_weapon_instance_ids=(held,)
                ),
            )
        weapon = loader.get_weapon(weapon_intent.weapon_id) if weapon_intent.weapon_id else None
    if input_admission is not None:
        return input_admission
    if intent.target_cell is not None:
        occupants = (
            () if position_only else attack_position_occupants(state, actor_id, intent.target_cell)
        )
        if len(occupants) > 1:
            return refused("unsupported", "attack.position", "aim cell has ambiguous occupancy")
        if not occupants:
            return _empty_position_admission(
                snapshot,
                current,
                intent,
                weapon,
                stat_block_activity,
                stat_block_item_range,
                actors,
                action_grant=grant,
            )
        intent = intent.model_copy(update={"target_id": occupants[0]})
    target = actors.get(intent.target_id or "")
    if (
        target is None
        or target.entity_id == actor_id
        or target.entity_id in state.dead_ids
        or not target.is_alive
    ):
        return refused("rejected", "target_invalid", "target must be a present living actor")
    target_state = next(a for a in snapshot.character_states if a.entity_id == target.entity_id)
    try:
        target = target.model_copy(
            update={
                "ac": snapshot_current_armor_class(
                    target_state,
                    snapshot,
                    loader,
                    target_effects=effects_by_target.get(target.entity_id, ()),
                )
            }
        )
    except (TypeError, ValueError) as exc:
        return refused("unsupported", "snapshot.capability", str(exc))
    actors[target.entity_id] = target
    if any(
        effect.target_id == target.entity_id
        and not effect.disabled
        and any(change.key in ("ac.min", "system.attributes.ac.min") for change in effect.changes)
        for effect in effects_by_target.get(target.entity_id, ())
    ):
        target_ac_floor = None
    if refusal := _attack_economy_refusal(current, intent, grant):
        return refusal
    activity, range_bands, maximum, range_failure = attack_range_for_plan(
        current, stat_block_activity, stat_block_item_range, weapon
    )
    if range_failure is not None:
        return range_failure
    topology = GridTopology(GridScene.model_validate(snapshot.scene_state.grid.model_dump()))
    origin = state.actor_zone.get(actor_id)
    destination = state.actor_zone.get(target.entity_id)
    if origin is None or destination is None:
        return refused("unsupported", "attack.position", "attacker or target position is unknown")
    distance = topology.distance_ft(origin, destination) if origin and destination else None
    if distance is None:
        return refused("unsupported", "attack.position", "attacker or target position is invalid")
    if (
        origin
        and destination
        and maximum is not None
        and not topology.within_range(origin, destination, maximum)
    ):
        return refused("rejected", "out_of_range", "target is beyond the attack reach or range")
    if origin and destination and not topology.has_line_of_sight(origin, destination):
        return refused("rejected", "total_cover", "target has total cover from the attacker")
    cover = (
        topology.cover_between(
            origin,
            destination,
            occupied_cells=(
                cell
                for entity_id, cell in state.actor_zone.items()
                if entity_id not in {actor_id, target.entity_id}
            ),
        )
        if origin and destination
        else "none"
    )
    if cover == "total":
        return refused("rejected", "total_cover", "target has total cover from the attacker")
    return AttackAdmission(
        status="accepted",
        plan=AttackPlan(
            current,
            target,
            weapon,
            activity,
            distance,
            range_bands,
            profile,
            target_walk_bonus,
            target_ac_floor,
            grant,
            participants=tuple(actors.values()),
            cover=cover,
        ),
    )
