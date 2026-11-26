"""Complete, explicit snapshot DTOs mapped from the Batch 1 inventory.

Mechanical fields are explicit except optional additive projections. These
local versioned types do not freeze the cross-repository ABI.
"""

from __future__ import annotations

from dataclasses import fields
from typing import Annotated, Any, Literal, Self

from dnd5e_srd_data.schema.monster import CreatureSize, MonsterTraitMechanic
from dnd5e_srd_data.schema.spell import Spell
from pydantic import (
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    ValidationInfo,
    field_serializer,
    field_validator,
    model_validator,
)
from pydantic_core import to_json

from dnd5e_engine.activities.conjuration import StatBlockMagnitudes, TransformSource
from dnd5e_engine.effect_lifecycle import EffectIdentity, OngoingEffectLifecycle, effect_identity
from dnd5e_engine.evaluation_base import EvaluationModel
from dnd5e_engine.evaluation_casting import CastingState, CastingStateV20
from dnd5e_engine.evaluation_duration_clock import CombatDurationClock
from dnd5e_engine.evaluation_effects import (
    EffectLifecycleApplicationState,
    EffectLifecycleSpecState,
    EffectState,
    OngoingEffectLifecycleState,
    RepeatSaveState,
    explicit_effect_fields,
)
from dnd5e_engine.evaluation_reaction_state import PredeclaredReactionState
from dnd5e_engine.evaluation_resources import FeatureResource, ResourceState, SlotResource
from dnd5e_engine.events import DamageType
from dnd5e_engine.movement import MovementLedger
from dnd5e_engine.outcome import DeathRecord
from dnd5e_engine.persistent_areas import PersistentArea
from dnd5e_engine.reactions import ActiveReactionResponse
from dnd5e_engine.specs import LightLevel, Obscurement, WallSegment, validate_projected_grid_light
from dnd5e_engine.timed_activities import PendingTimedActivity
from dnd5e_engine.types.checks import HelpCheckGrant
from dnd5e_engine.types.combat import Combatant, FightingStyle, MonsterActionUses, WornArmor
from dnd5e_engine.types.conditions import ConditionScope
from dnd5e_engine.types.effects import ActiveEffectDuration
from dnd5e_engine.types.objects import CombatObject


class DeathSaveRecord(EvaluationModel):
    """Represent explicit death-save counters and stabilization state."""

    successes: Annotated[int, Field(ge=0, le=3)]
    failures: Annotated[int, Field(ge=0, le=4)]
    is_stable: bool


class ClosureDeath(EvaluationModel):
    """Strict boundary for the death records now admitted by combat.close."""

    target_id: Annotated[str, Field(min_length=1)]
    target_kind: Literal["character", "npc", "monster"]
    location_id: Annotated[str, Field(min_length=1)]
    reason: Literal["damage", "death_saves", "instant_kill"]
    killer_id: str | None


class ConditionRecord(EvaluationModel):
    """Represent a typed actor condition in the fixed snapshot."""

    condition: str
    source_entity_id: str
    scope: ConditionScope
    duration_rounds: int | None
    save_dc: int | None
    applied_round: int
    exhaustion_level: int
    source_effect_id: str | None


class SensesState(EvaluationModel):
    """Represent the actor's explicit mechanical sense capabilities."""

    darkvision: int | None
    blindsight: int | None
    tremorsense: int | None
    truesight: int | None


class MovementModesState(EvaluationModel):
    """Represent explicit movement speeds available to the actor."""

    climb: int | None
    swim: int | None
    fly: int | None
    burrow: int | None


class MovementLedgerState(MovementLedger):
    """Boundary fields cannot silently become a fresh turn's default ledger."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, revalidate_instances="always"
    )

    spent_ft: Annotated[int, Field(ge=0)] = Field(...)
    distance_ft: Annotated[int, Field(ge=0)] = Field(...)
    active_mode: Literal["walk", "crawl", "climb", "swim"] = Field(...)
    dash_count: Annotated[int, Field(ge=0)] = Field(...)


class TimedActivitiesState(EvaluationModel):
    """Represent current timed activity records supplied to evaluation."""

    pending: list[PendingTimedActivity]
    next_sequence: Annotated[int, Field(ge=0)]


class MechanicalGrid(EvaluationModel):
    """Represent the explicit scene geometry required by mechanical evaluation."""

    width: Annotated[int, Field(ge=1)]
    height: Annotated[int, Field(ge=1)]
    cell_size_ft: Annotated[int, Field(ge=1)]
    blocked_cells: list[str]
    wall_segments: list[WallSegment]
    cover_cells: dict[str, Literal["half", "three_quarters", "total"]]
    difficult_terrain_cells: list[str]
    lighting: dict[str, LightLevel]
    default_lighting: LightLevel
    obscurement_cells: dict[str, Obscurement]
    sunlight: bool
    sunlight_overrides: dict[str, bool] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    magical_darkness_cells: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def _check_projected_light(self) -> Self:
        """Require coherent fixed sunlight and magical-darkness projections."""
        validate_projected_grid_light(
            self.width,
            self.height,
            self.sunlight_overrides,
            self.magical_darkness_cells,
            self.lighting,
            self.default_lighting,
        )
        return self


class CharacterState(EvaluationModel):
    """Represent fixed actor mechanics supplied by the authoritative host."""

    entity_id: str
    entity_type: Literal["Character", "Monster", "NPC"]
    name: str
    initiative: int
    hp_current: int
    temp_hp: int
    is_alive: bool
    conditions: list[ConditionRecord]
    hp_max: int
    ac: int
    attack_bonus: int | None
    attack_rolls_made_this_turn: int
    damage_dice: str
    damage_type: DamageType
    behavior_profile: str
    strength: int
    dexterity: int
    constitution: int
    intelligence: int
    wisdom: int
    charisma: int
    proficiency_bonus_override: int | None
    save_proficiencies: list[str]
    skill_proficiencies: list[str]
    skill_expertise: list[str]
    skill_check_bonuses: dict[str, int]
    jack_of_all_trades: bool
    reliable_talent: bool
    stealth_disadvantage: bool
    tool_proficiencies: tuple[str, ...]
    weapon_proficiencies: list[str] | None
    death_saves: DeathSaveRecord | None
    creature_type: str | None
    creature_size: CreatureSize
    damage_resistances: list[DamageType]
    damage_immunities: list[DamageType]
    damage_vulnerabilities: list[DamageType]
    condition_immunities: list[str]
    senses: SensesState
    concentration_effect_id: str | None
    character_level: int
    action_available: bool
    bonus_action_available: bool
    reaction_available: bool
    action_taken_this_turn: bool
    bonus_action_taken_this_turn: bool
    attack_action_attacks_made: int
    action_grants_spent: tuple[tuple[str, str], ...]
    action_grant_groups_spent: tuple[str, ...]
    base_speed: int
    movement_remaining: int
    movement_modes: MovementModesState
    melee_reach_ft: int
    granted_features: tuple[str, ...] | None
    class_slug: str | None
    classes: dict[str, int]
    fighting_styles: tuple[FightingStyle, ...]
    carried_item_slugs: tuple[str, ...]
    worn_armor: WornArmor | None
    shield_equipped: bool
    subclass_slug: str | None
    species_slug: str | None
    last_damaged_by: str | None
    disengaging_this_turn: bool
    sneak_attack_spent_this_turn: bool
    attacks_remaining: int
    attack_action_engaged: bool
    light_weapon_swing_slug: str | None
    restricted_light_weapon_swing_slug: str | None
    offhand_attack_spent: bool
    dodging: bool
    trait_mechanics: list[MonsterTraitMechanic]
    physical_resistances_nonmagical_only: bool
    legendary_actions_max: int
    legendary_actions_remaining: int
    legendary_resistances_max: int
    legendary_resistances_remaining: int
    has_fled: bool
    spellcasting_ability: str | None
    loading_weapon_fired_this_action: bool
    cleave_spent_this_turn: bool
    flurry_strikes_remaining: int
    extra_actions_remaining: int
    action_surge_used_this_turn: bool
    spell_slots: dict[int, int]
    pact_slots: dict[int, int]
    spells_known: list[str] = Field(default_factory=list)
    custom_counters: dict[str, dict[str, int]]

    @model_validator(mode="after")
    def mechanical_bounds(self) -> Self:
        """Validate actor identity, HP, counters and spell slot bounds."""
        if not self.entity_id or self.hp_max <= 0 or not 0 <= self.hp_current <= self.hp_max:
            raise ValueError("invalid actor identity or HP bounds")
        numeric = (
            self.temp_hp,
            self.attacks_remaining,
            self.attack_rolls_made_this_turn,
            self.attack_action_attacks_made,
            self.movement_remaining,
            self.flurry_strikes_remaining,
            self.extra_actions_remaining,
        )
        if any(value < 0 for value in numeric):
            raise ValueError("negative actor mechanical counter")
        if any(
            level not in range(1, 10) or count < 0
            for pool in (self.spell_slots, self.pact_slots)
            for level, count in pool.items()
        ):
            raise ValueError("invalid spell slot pool")
        return self


class CharacterStateV2(CharacterState):
    """Extend actor input with explicit equipment instances and hand/grip facts."""

    weapon_in_hands: Annotated[str, Field(min_length=1)] | None
    held_weapon_instance_id: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    worn_armor_instance_id: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    equipped_shield_instance_id: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    offhand_item_instance_id: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    worn_item_instance_ids: tuple[Annotated[str, Field(min_length=1)], ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    weapon_grip: Literal["none", "one_handed", "two_handed"]
    other_hand_occupied: bool
    weapon_mastery_slugs: tuple[Annotated[str, Field(min_length=1)], ...]

    @model_validator(mode="after")
    def equipment_consistency(self) -> Self:
        """Check held weapon/grip, carried identity and hand/shield consistency."""
        if (self.weapon_in_hands is None) != (self.weapon_grip == "none"):
            raise ValueError("weapon identity and declared grip disagree")
        if self.weapon_in_hands is not None and self.weapon_in_hands not in self.carried_item_slugs:
            raise ValueError("held weapon is absent from supplied equipment")
        if self.weapon_grip == "two_handed" and (self.other_hand_occupied or self.shield_equipped):
            raise ValueError("two-handed grip conflicts with an occupied other hand")
        if len(set(self.weapon_mastery_slugs)) != len(self.weapon_mastery_slugs):
            raise ValueError("duplicate weapon mastery identity")
        if len(set(self.worn_item_instance_ids)) != len(self.worn_item_instance_ids):
            raise ValueError("duplicate worn item identity")
        return self


class SceneState(EvaluationModel):
    """Associate mechanical scene identity with its supplied grid."""

    scene_id: Annotated[str, Field(min_length=1)]
    grid: MechanicalGrid


class ConditionLink(EvaluationModel):
    """Associate a condition with its originating effect identity."""

    identity: EffectIdentity
    statuses: list[str]


class LifecycleRecord(EvaluationModel):
    """Associate an effect identity with its explicit lifecycle clock."""

    identity: EffectIdentity
    state: OngoingEffectLifecycle

    @field_validator("state", mode="before", json_schema_input_type=OngoingEffectLifecycleState)
    @classmethod
    def complete_clock(cls, value: Any, info: ValidationInfo) -> Any:
        """Require explicit nested lifecycle fields and restore the runtime clock."""
        if isinstance(value, OngoingEffectLifecycle):
            value = {
                field.name: explicit_effect_fields(getattr(value, field.name))
                for field in fields(OngoingEffectLifecycle)
            }
        if isinstance(value, dict):
            if set(value) != {field.name for field in fields(OngoingEffectLifecycle)}:
                raise ValueError("all lifecycle clock fields must be explicit")
            application = value.get("application")
            if not isinstance(application, dict) or set(application) != set(
                EffectLifecycleApplicationState.model_fields
            ):
                raise ValueError("all captured lifecycle application fields must be explicit")
            spec = application.get("spec")
            if not isinstance(spec, dict) or set(spec) != set(
                EffectLifecycleSpecState.model_fields
            ):
                raise ValueError("all captured lifecycle spec fields must be explicit")
            repeat = spec.get("repeat_save")
            if repeat is not None and (
                not isinstance(repeat, dict) or set(repeat) != set(RepeatSaveState.model_fields)
            ):
                raise ValueError("all repeat-save fields must be explicit")
            # Preserve JSON's array semantics without enabling Python coercion or
            # the authoring models' default/lax nested validation.
            wire = (
                OngoingEffectLifecycleState.model_validate_json(to_json(value))
                if info.mode == "json"
                else OngoingEffectLifecycleState.model_validate(value)
            )
            return wire.clock()
        return value

    @field_serializer("state")
    def explicit_clock(self, value: OngoingEffectLifecycle) -> OngoingEffectLifecycleState:
        """Serialize every lifecycle clock field into the explicit wire model."""
        return OngoingEffectLifecycleState.model_validate(
            {
                field.name: explicit_effect_fields(getattr(value, field.name))
                for field in fields(value)
            }
        )


class EffectTurnRecord(EvaluationModel):
    """Record the current turn lifecycle facts needed by effect resolution."""

    identity: tuple[str, str, str]
    turn: int


class PersistentAreasState(EvaluationModel):
    """Represent persistent area mechanics included in the fixed snapshot."""

    areas: list[PersistentArea]
    next_sequence: int
    next_turn_start_effects: tuple[EffectTurnRecord, ...]


class ObjectState(EvaluationModel):
    """Represent explicit combat object mechanics supplied by the host."""

    objects: list[CombatObject]
    used_ids: set[str]


class ConstructState(EvaluationModel):
    """Represent construct mechanics in the supplied snapshot."""

    construct_id: str
    owner_id: str
    spell_id: str
    cell: str
    slot_level: int
    anchor: tuple[str, str, str]
    cast_round: int


class TransformState(EvaluationModel):
    """Represent active transformation mechanics in the supplied snapshot."""

    entity_id: str
    form_slug: str
    source: TransformSource
    effect_id: str
    origin: str
    original_actor: CharacterStateV2 | CharacterState
    replaced_fields: tuple[str, ...]
    original_monster_slug: str | None
    original_action_uses: dict[str, MonsterActionUses] | None
    form_proficiency_bonus: int
    attacks_per_action: int
    clears_temp_hp_on_end: bool


class SummonState(EvaluationModel):
    """Represent summon mechanics in the supplied snapshot."""

    entity_id: str
    owner_id: str
    spell_id: str
    stat_block_slug: str
    slot_level: int
    anchor: tuple[str, str, str]
    magnitudes: StatBlockMagnitudes
    attacks_per_action: int


class CombatState(EvaluationModel):
    """Represent current encounter workflow and mechanical component state without audit
    history.
    """

    combat_id: Annotated[str, Field(min_length=1)]
    initiative_ids: tuple[str, ...]
    party_ids: set[str]
    encounter_ids: set[str]
    current_turn_index: int
    round_number: int
    turn_serial: int
    timed_activities: TimedActivitiesState
    persistent_areas: PersistentAreasState
    combat_objects: ObjectState
    ended: bool
    actor_zone: dict[str, str]
    movement_ledgers: dict[str, MovementLedgerState]
    opportunity_attack_weapons: dict[str, str]
    monster_slug_by_entity: dict[str, str]
    xp_value_by_entity: dict[str, Annotated[int, Field(ge=0)]]
    deaths_recorded: list[DeathRecord]
    dead_ids: set[str]
    expended_resources: dict[str, dict[str, Annotated[int, Field(ge=0)]]]
    concentration_chain: dict[str, list[tuple[str, str, str]]]
    concentration_rounds_remaining: dict[str, int]
    conditions_by_effect: tuple[ConditionLink, ...]
    effect_lifecycles: tuple[LifecycleRecord, ...]
    pending_reactions: list[PredeclaredReactionState]
    active_reaction_responses: list[ActiveReactionResponse]
    damage_instance_sequence: int
    rider_uses: set[tuple[str, str, int]]
    processed_zero_hp_damage_instances: set[tuple[str, str]]
    reaction_effects_pending_expiry: dict[str, list[tuple[str, str, str]]]
    help_grants: dict[str, list[str]]
    help_check_grants: list[HelpCheckGrant]
    hidden_entities: set[str]
    vex_grants: dict[str, dict[str, int]]
    rage_bonus_extensions: set[str]
    sap_marks: dict[str, str]
    slow_marks: dict[str, set[str]]
    monster_action_uses_by_entity: dict[str, dict[str, MonsterActionUses]]
    monster_turn_start_done: tuple[int, str] | None
    last_ended_turn: tuple[int, str] | None
    departed_actor_id: str | None
    legendary_windows_used: set[tuple[int, str, str]]
    legendary_resistance_armed: dict[str, int]
    constructs: dict[str, ConstructState]
    transforms: dict[str, TransformState]
    summons: dict[str, SummonState]
    summon_counts: dict[str, int]

    @field_validator("deaths_recorded", mode="before")
    @classmethod
    def explicit_deaths(cls, value: object) -> object:
        """Restore complete typed death records from supplied death entries."""
        if isinstance(value, list):
            return [
                DeathRecord.model_validate(
                    ClosureDeath.model_validate(
                        record.model_dump() if isinstance(record, DeathRecord) else record
                    ).model_dump()
                )
                for record in value
            ]
        return value

    @model_validator(mode="after")
    def turn_bounds(self) -> Self:
        """Check initiative uniqueness, turn bounds, serials and disjoint combat sides."""
        if not self.initiative_ids or len(set(self.initiative_ids)) != len(self.initiative_ids):
            raise ValueError("initiative must contain unique actor identities")
        if not 0 <= self.current_turn_index < len(self.initiative_ids):
            raise ValueError("current turn is outside initiative")
        if self.round_number < 1 or self.turn_serial < 0 or self.damage_instance_sequence < 0:
            raise ValueError("invalid combat serial or round")
        if self.party_ids & self.encounter_ids:
            raise ValueError("combat sides overlap")
        return self


class InventoryEntry(EvaluationModel):
    """One owned homogeneous stack; charge balance is per remaining unit."""

    instance_id: Annotated[str, Field(min_length=1)]
    owner_id: Annotated[str, Field(min_length=1)]
    item_slug: Annotated[str, Field(min_length=1)]
    quantity: Annotated[int, Field(ge=0)]
    charges_remaining_per_unit: Annotated[int, Field(ge=0)]
    accessible: bool
    attuned_actor_id: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class InventoryState(EvaluationModel):
    """Explicit mechanical component shared by both scene contexts."""

    entries: tuple[InventoryEntry, ...]

    @model_validator(mode="after")
    def unique_instances(self) -> Self:
        """Reject duplicate inventory instance identities."""
        if len({entry.instance_id for entry in self.entries}) != len(self.entries):
            raise ValueError("duplicate inventory instance identity")
        return self


class SnapshotBase(EvaluationModel):
    """Validate shared fixed-input actor, effect, inventory and dependency closure."""

    snapshot_schema_version: Literal[
        "engine-snapshot/17", "engine-snapshot/18", "engine-snapshot/19", "engine-snapshot/20"
    ]
    session_id: Annotated[str, Field(min_length=1)]
    world_version: Annotated[int, Field(ge=0)]
    character_states: tuple[CharacterStateV2, ...]
    resource_state: ResourceState | None
    casting_state: CastingState | CastingStateV20 | None
    effect_states: tuple[EffectState, ...]
    inventory_state: InventoryState
    scene_state: SceneState

    @field_validator("casting_state", mode="before")
    @classmethod
    def versioned_casting(
        cls, value: Any, info: ValidationInfo
    ) -> CastingState | CastingStateV20 | None:
        """Select the casting DTO by snapshot version, including the ambiguous empty state."""
        if value is None:
            return None
        model = (
            CastingStateV20
            if info.data.get("snapshot_schema_version") == "engine-snapshot/20"
            else CastingState
        )
        return (
            model.model_validate_json(to_json(value))
            if info.mode == "json"
            else model.model_validate(value)
        )

    @field_serializer("character_states", mode="wrap")
    def canonical_actor_serialization(
        self, actors: tuple[CharacterStateV2, ...], handler: SerializerFunctionWrapHandler
    ) -> Any:
        """Honor nested serialization filters, then omit /20's duplicate spell mirror."""
        serialized = handler(actors)
        if self.snapshot_schema_version != "engine-snapshot/20":
            return serialized
        return type(serialized)(
            {key: value for key, value in actor.items() if key != "spells_known"}
            for actor in serialized
        )

    @model_validator(mode="after")
    def identities(self) -> Self:
        """Validate unique identities and referenced ownership in the supplied component."""
        ids = [actor.entity_id for actor in self.character_states]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate snapshot actor identity")
        identities = [effect_identity(effect) for effect in self.effect_states]
        instances = [key[3] for key in identities if len(key) == 4]
        if (
            len(set(identities)) != len(identities)
            or len(set(instances)) != len(instances)
            or any(key[0] not in ids for key in identities)
        ):
            raise ValueError("duplicate effect identity or absent effect target")
        if any(entry.owner_id not in ids for entry in self.inventory_state.entries):
            raise ValueError("inventory owner is absent from snapshot")
        if self.snapshot_schema_version in (
            "engine-snapshot/18",
            "engine-snapshot/19",
            "engine-snapshot/20",
        ):
            entries = {entry.instance_id: entry for entry in self.inventory_state.entries}
            for actor in self.character_states:
                held = actor.held_weapon_instance_id
                if (held is None) != (actor.weapon_in_hands is None):
                    raise ValueError("held weapon requires an explicit inventory instance")
                if held is not None:
                    entry = entries.get(held)
                    if (
                        entry is None
                        or entry.owner_id != actor.entity_id
                        or entry.item_slug != actor.weapon_in_hands
                        or entry.quantity != 1
                        or not entry.accessible
                    ):
                        raise ValueError("held weapon conflicts with the supplied inventory")
                equipment_ids = (
                    actor.worn_armor_instance_id,
                    actor.equipped_shield_instance_id,
                    actor.offhand_item_instance_id,
                )
                if self.snapshot_schema_version == "engine-snapshot/18":
                    if any(identity is not None for identity in equipment_ids):
                        raise ValueError("additional equipment instances require snapshot/19")
                    continue
                if (actor.worn_armor_instance_id is None) != (actor.worn_armor is None):
                    raise ValueError("worn armor requires an explicit inventory instance")
                if (actor.equipped_shield_instance_id is None) != (not actor.shield_equipped):
                    raise ValueError("equipped shield requires an explicit inventory instance")
                if actor.other_hand_occupied != (
                    actor.shield_equipped or actor.offhand_item_instance_id is not None
                ) or (actor.shield_equipped and actor.offhand_item_instance_id is not None):
                    raise ValueError("offhand occupancy conflicts with equipped instances")
                bound_ids = (held, *equipment_ids)
                if len({identity for identity in bound_ids if identity is not None}) != sum(
                    identity is not None for identity in bound_ids
                ):
                    raise ValueError("equipped instances must be distinct")
                for identity in equipment_ids:
                    if identity is None:
                        continue
                    entry = entries.get(identity)
                    if (
                        entry is None
                        or entry.owner_id != actor.entity_id
                        or entry.quantity != 1
                        or not entry.accessible
                    ):
                        raise ValueError("equipped instance conflicts with the supplied inventory")
        elif any(
            any(
                identity is not None
                for identity in (
                    actor.held_weapon_instance_id,
                    actor.worn_armor_instance_id,
                    actor.equipped_shield_instance_id,
                    actor.offhand_item_instance_id,
                )
            )
            for actor in self.character_states
        ):
            raise ValueError("held weapon instances require the current snapshot version")
        return self

    @model_validator(mode="after")
    def casting_closure(self) -> Self:
        """Require casting owners/repertoires to agree with the snapshot actor mirrors."""
        mirrors = ["spells_known" in actor.model_fields_set for actor in self.character_states]
        if self.snapshot_schema_version == "engine-snapshot/20" and any(mirrors):
            raise ValueError("snapshot /20 forbids actor spells_known mirror")
        if self.snapshot_schema_version != "engine-snapshot/20" and not all(mirrors):
            raise ValueError("legacy snapshot requires actor spells_known mirror")
        if self.snapshot_schema_version == "engine-snapshot/20":
            if self.casting_state is not None and not isinstance(
                self.casting_state, CastingStateV20
            ):
                raise ValueError("snapshot /20 requires canonical casting sources")
        elif isinstance(self.casting_state, CastingStateV20):
            raise ValueError("legacy snapshot requires legacy casting sources")
        if self.casting_state is not None:
            actors = {a.entity_id: a for a in self.character_states}
            if any(a.actor_id not in actors for a in self.casting_state.actors):
                raise ValueError("casting source owner is absent")
            for entry in self.casting_state.actors:
                known = {s for source in entry.sources for s in source.known_spells}
                if self.snapshot_schema_version != "engine-snapshot/20" and known != set(
                    actors[entry.actor_id].spells_known
                ):
                    raise ValueError("casting repertoire contradicts actor mirror")
        return self

    @model_validator(mode="after")
    def owned_resource_closure(self) -> Self:
        """Validate owned resource pools against the supplied actor closure."""
        if self.resource_state is None:
            return self
        actors = {a.entity_id: a for a in self.character_states}
        if any(p.owner_id not in actors for p in self.resource_state.pools):
            raise ValueError("resource owner is absent")
        for actor in actors.values():
            pools = [p for p in self.resource_state.pools if p.owner_id == actor.entity_id]
            for kind, current in (
                ("spell_slot", actor.spell_slots),
                ("pact_slot", actor.pact_slots),
            ):
                if {
                    p.level: p.current
                    for p in pools
                    if isinstance(p, SlotResource) and p.kind == kind
                } != current:
                    raise ValueError("slot resource component contradicts actor balance")
            features = {
                "feature_use:" + p.feature_slug: {"spent": p.maximum - p.current}
                for p in pools
                if isinstance(p, FeatureResource)
            }
            if features != {
                k: v for k, v in actor.custom_counters.items() if k.startswith("feature_use:")
            }:
                raise ValueError("feature resource component contradicts actor spent balance")
        return self


class CombatSnapshot(SnapshotBase):
    """Supply complete necessary combat mechanics for one stateless evaluation."""

    snapshot_kind: Literal["combat"]
    combat_state: CombatState
    duration_clocks: tuple[CombatDurationClock, ...] = Field(
        default=(), exclude_if=lambda clocks: not clocks
    )

    @model_validator(mode="after")
    def dependency_closure(self) -> Self:
        """Validate complete mechanical references among snapshot components."""
        ids = {actor.entity_id for actor in self.character_states}
        state = self.combat_state
        if any(p.owner_id not in ids for p in state.pending_reactions) or len(
            {p.owner_id for p in state.pending_reactions}
        ) != len(state.pending_reactions):
            raise ValueError("duplicate or absent predeclared reaction owner")
        if set(state.initiative_ids) != ids or set(state.actor_zone) != ids:
            raise ValueError("snapshot roster/position closure is incomplete")
        if not (state.party_ids | state.encounter_ids | set(state.summons)) <= ids:
            raise ValueError("snapshot sides reference missing actors")
        if set(state.movement_ledgers) != ids:
            raise ValueError("snapshot movement ledger closure is incomplete")
        if not set(state.monster_slug_by_entity) <= ids:
            raise ValueError("stat-block binding references an absent actor")
        if not state.encounter_ids <= set(state.xp_value_by_entity) <= ids:
            raise ValueError("snapshot Host XP closure is incomplete")
        if self.duration_clocks:
            effect_ids = {effect_identity(effect) for effect in self.effect_states}
            clock_ids = {clock.identity for clock in self.duration_clocks}
            if len(clock_ids) != len(self.duration_clocks) or not clock_ids <= effect_ids:
                raise ValueError("combat duration requires one clock per matching active effect")
        for transform in state.transforms.values():
            if any(field not in CharacterState.model_fields for field in transform.replaced_fields):
                raise ValueError("unknown transformed actor field")
        return self


class NPCStatBlockBinding(EvaluationModel):
    """Approved actor-to-template fact, not authority to create an actor."""

    actor_id: Annotated[str, Field(min_length=1)]
    monster_slug: Annotated[str, Field(min_length=1)]
    data_revision: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


class CombatSetupState(EvaluationModel):
    """Explicit selected encounter facts; local candidate, not creation permission."""

    combat_id: Annotated[str, Field(min_length=1)]
    party_ids: tuple[str, ...]
    encounter_ids: tuple[str, ...]
    roll_order: tuple[str, ...]
    actor_zone: dict[str, str]
    fixed_initiative: dict[str, int | None]
    initiative_modifiers: dict[str, int | None]
    surprised_ids: set[str]
    xp_value_by_entity: dict[str, Annotated[int, Field(ge=0)]]
    opportunity_attack_weapons: dict[str, str]
    npc_stat_blocks: tuple[NPCStatBlockBinding, ...]
    timed_activities: TimedActivitiesState
    persistent_areas: PersistentAreasState
    combat_objects: ObjectState

    @model_validator(mode="after")
    def closure(self) -> Self:
        """Validate complete component references and cross-field invariants."""
        from dnd5e_engine.spatial import canonical_cell_id

        ids = set(self.roll_order)
        if (
            not self.party_ids
            or not self.encounter_ids
            or self.roll_order != self.party_ids + self.encounter_ids
            or len(ids) != len(self.roll_order)
            or any(
                set(facts) != ids
                for facts in (self.actor_zone, self.fixed_initiative, self.initiative_modifiers)
            )
            or not self.surprised_ids <= ids
            or set(self.xp_value_by_entity) != set(self.encounter_ids)
            or not set(self.opportunity_attack_weapons) <= ids
            or len({b.actor_id for b in self.npc_stat_blocks}) != len(self.npc_stat_blocks)
            or not {b.actor_id for b in self.npc_stat_blocks} <= set(self.encounter_ids)
            or any(canonical_cell_id(c) != c for c in self.actor_zone.values())
        ):
            raise ValueError("incomplete/noncanonical combat setup closure")
        return self


class NonCombatSnapshot(SnapshotBase):
    """Supply explicit noncombat mechanics and optional fresh-combat setup inputs."""

    snapshot_kind: Literal["non_combat"]
    combat_setup: CombatSetupState | None

    @model_validator(mode="after")
    def setup_actors(self) -> Self:
        """Validate setup actor identity and required initialization relationships."""
        if self.combat_setup is not None and set(self.combat_setup.roll_order) != {
            a.entity_id for a in self.character_states
        }:
            raise ValueError("combat setup and complete snapshot actors disagree")
        return self


StateSnapshot = Annotated[
    CombatSnapshot | NonCombatSnapshot,
    Field(discriminator="snapshot_kind"),
]

# Legacy retained dataclasses use TYPE_CHECKING-only forward references. Resolve
# them explicitly for the portable schema; importing a runtime combat is unnecessary.
_SNAPSHOT_TYPES = {
    "Spell": Spell,
    "Combatant": Combatant,
    "ActiveEffectDuration": ActiveEffectDuration,
}
for _snapshot_model in (
    TimedActivitiesState,
    PersistentAreasState,
    CombatState,
    CombatSnapshot,
    NonCombatSnapshot,
):
    _snapshot_model.model_rebuild(_types_namespace=_SNAPSHOT_TYPES)
