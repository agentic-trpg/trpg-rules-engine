"""Versioned local request/result contracts with explicit failure boundaries."""

from typing import Annotated, Literal, Self, cast

from dnd5e_srd_data.loader import AssetLoader
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator
from pydantic_core import to_json

from dnd5e_engine.evaluation_base import EvaluationModel
from dnd5e_engine.evaluation_cast_activity import (
    CAST_ACTIVITY_SCHEMA_VERSION as CAST_ACTIVITY_SCHEMA_VERSION,
)
from dnd5e_engine.evaluation_cast_activity import (
    ExplorationCastActivityPayload as ExplorationCastActivityPayload,
)
from dnd5e_engine.evaluation_cast_activity import WorldCastActivityBegin
from dnd5e_engine.evaluation_check_facts import AttackVisualEffectFact, CreatureSightFact
from dnd5e_engine.evaluation_delta import (
    CombatEffectCreate,
    InventorySpendCharge,
    SpellMaterialConsume,
    StateDelta,
    WorldRestEffectEnd,
)
from dnd5e_engine.evaluation_environmental_contracts import (
    EnvironmentalCreatureTarget,
    EnvironmentalMagicEffectFacts,
    EnvironmentalMagicEffectTarget,
    VisualTargetFact,
    WorldEnvironmentalEffectCreate,
    WorldEnvironmentalEffectEnd,
    WorldVisualEffectCreate,
)
from dnd5e_engine.evaluation_environmental_contracts import (
    EnvironmentalItemFacts as EnvironmentalItemFacts,
)
from dnd5e_engine.evaluation_environmental_contracts import (
    EnvironmentalItemTarget as EnvironmentalItemTarget,
)
from dnd5e_engine.evaluation_environmental_contracts import (
    EnvironmentalPointTarget as EnvironmentalPointTarget,
)
from dnd5e_engine.evaluation_environmental_contracts import (
    ExplorationEnvironmentalSpellCastPayload as ExplorationEnvironmentalSpellCastPayload,
)
from dnd5e_engine.evaluation_identify import (
    IDENTIFY_ACTIVITY_SCHEMA_VERSION as IDENTIFY_ACTIVITY_SCHEMA_VERSION,
)
from dnd5e_engine.evaluation_identify import IDENTIFY_SPELL_ID
from dnd5e_engine.evaluation_resources import HitDieSpend
from dnd5e_engine.evaluation_rng import RNGContext, RNGTransition
from dnd5e_engine.evaluation_roll_bonus import RollBonusFact
from dnd5e_engine.evaluation_ruleset import RulesetBinding
from dnd5e_engine.evaluation_spell_termination import (
    SPELL_TERMINATION_SCHEMA_VERSION,
    SpellApplicationFacts,
    SpellEndFacts,
    WorldSpellEnd,
    spell_cast_ends,
)
from dnd5e_engine.evaluation_stages import EventStageFacts
from dnd5e_engine.evaluation_state import CombatSnapshot, NonCombatSnapshot, StateSnapshot
from dnd5e_engine.events import (
    ALL_COMBAT_EVENT_TYPES,
    Ability,
    AdvantageSource,
    CheckContext,
    CombatEvent,
    ObjectIdentified,
    RequiredSense,
)
from dnd5e_engine.intents import PlayerIntent
from dnd5e_engine.rules.skills import Skill
from dnd5e_engine.types.checks import CheckRequest, GrantedDie

SCHEMA_VERSION = "engine-evaluation/30"
ATTACK_RESOLUTION_SCHEMA_VERSION = "engine-evaluation/49"
SAVE_ROLL_BONUS_SCHEMA_VERSION = "engine-evaluation/50"
ENVIRONMENTAL_SPELL_SCHEMA_VERSION = "engine-evaluation/31"
FOG_CLOUD_SCHEMA_VERSION = "engine-evaluation/46"
FAERIE_FIRE_SCHEMA_VERSION = "engine-evaluation/47"
CHARGED_ITEM_SCHEMA_VERSION = "engine-evaluation/32"
STAFF_CAST_SCHEMA_VERSION = "engine-evaluation/41"
MULTI_SPELL_SCHEMA_VERSION = "engine-evaluation/33"
WARD_SPELL_SCHEMA_VERSION = "engine-evaluation/48"
SPATIAL_EFFECT_END_SCHEMA_VERSION = "engine-evaluation/34"
DISPEL_MAGIC_SCHEMA_VERSION = "engine-evaluation/42"
MATERIAL_SPELL_SCHEMA_VERSION = "engine-evaluation/35"
CONDITION_CHOICE_SCHEMA_VERSION = "engine-evaluation/45"
MAX_EXPLORATION_SPELL_TARGETS = 10
EvaluationVersion = Literal[
    "engine-evaluation/24",
    "engine-evaluation/25",
    "engine-evaluation/26",
    "engine-evaluation/27",
    "engine-evaluation/28",
    "engine-evaluation/29",
    "engine-evaluation/30",
    "engine-evaluation/31",
    "engine-evaluation/32",
    "engine-evaluation/33",
    "engine-evaluation/34",
    "engine-evaluation/35",
    "engine-evaluation/36",
    "engine-evaluation/37",
    "engine-evaluation/40",
    "engine-evaluation/41",
    "engine-evaluation/42",
    "engine-evaluation/45",
    "engine-evaluation/46",
    "engine-evaluation/47",
    "engine-evaluation/48",
    "engine-evaluation/49",
    "engine-evaluation/50",
]


class ItemUsePayload(EvaluationModel):
    """Select an owned inventory instance, activity and target for combat item evaluation."""

    kind: Literal["combat.item"]
    instance_id: Annotated[str, Field(min_length=1)]
    activity_id: Annotated[str, Field(min_length=1)]
    target_id: Annotated[str, Field(min_length=1)]


class ExplorationItemAreaTarget(EvaluationModel):
    """Select a visible center and up to six creatures for a supported area cast."""

    center_cell: Annotated[str, Field(min_length=1)]
    target_ids: Annotated[
        tuple[Annotated[str, Field(min_length=1)], ...], Field(min_length=1, max_length=6)
    ]

    @field_validator("target_ids")
    @classmethod
    def distinct_targets(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        """Prevent paying once to heal the same creature repeatedly."""
        if len(set(values)) != len(values):
            raise ValueError("area item targets must be distinct")
        return values


class ExplorationItemAreaFacts(EvaluationModel):
    """Carry the authenticated caster cell, visible center and exact target cells."""

    source_cell: Annotated[str, Field(min_length=1)]
    visible_center_cell: Annotated[str, Field(min_length=1)]
    target_cells: Annotated[dict[str, str], Field(min_length=1, max_length=6)]


class ExplorationItemUsePayload(EvaluationModel):
    """Select an owned instance, its activity and either a creature or a bounded area."""

    kind: Literal["world.use_item"]
    instance_id: Annotated[str, Field(min_length=1)]
    activity_id: Annotated[str, Field(min_length=1)]
    target_id: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    area_target: ExplorationItemAreaTarget | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    cast_level: Annotated[int, Field(ge=1, le=9)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def choose_target(self) -> Self:
        """Require exactly one declared target form."""
        if (self.target_id is None) == (self.area_target is None):
            raise ValueError("item cast requires a creature or an area selection")
        return self


class ExplorationSpellCastPayload(EvaluationModel):
    """Select one prepared spell source, slot and target for exploration casting."""

    kind: Literal["world.cast_spell"]
    spell_id: Annotated[str, Field(min_length=1)]
    spell_source_id: Annotated[str, Field(min_length=1)]
    slot_level: Annotated[int, Field(ge=0, le=9)]
    target_id: Annotated[str, Field(min_length=1)]
    target_ids: tuple[Annotated[str, Field(min_length=1)], ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    selected_skill: Skill | None = Field(default=None, exclude_if=lambda value: value is None)
    material_instance_id: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    selected_condition: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    selected_condition_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _validate_condition_selection(self) -> Self:
        """Accept one explicit condition selector, independently of the spell asset."""
        if self.selected_condition is not None and self.selected_condition_id is not None:
            raise ValueError("select an independent condition by name or identity")
        if self.selected_condition_id is not None and self.material_instance_id is not None:
            raise ValueError("exact condition selection does not use a selected material")
        if self.target_ids is not None and (
            self.spell_id not in ("bless", "bane")
            or not self.target_ids
            or len(self.target_ids) > MAX_EXPLORATION_SPELL_TARGETS
            or self.target_ids[0] != self.target_id
            or len(set(self.target_ids)) != len(self.target_ids)
            or self.selected_skill is not None
            or self.has_condition_choice
        ):
            raise ValueError("ordered ward targets require a Bless or Bane cast")
        return self

    @property
    def has_condition_choice(self) -> bool:
        """Report whether the cast supplied either condition selector."""
        return self.selected_condition is not None or self.selected_condition_id is not None


class IndependentConditionSelection(EvaluationModel):
    """Bind a host-authorized condition ID to its position in the fixed target input."""

    target_id: Annotated[str, Field(min_length=1)]
    condition_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    index: Annotated[int, Field(ge=0)]


class ExplorationSpellPositions(EvaluationModel):
    """Carry fixed caster and target cells and facts verified by the host.

    Willingness applies to the named creature in this cast only. An omitted
    willingness fact leaves another creature's willingness unknown. Visibility
    records the caster's confirmed sight of the named creature in this snapshot.
    """

    source_cell: Annotated[str, Field(min_length=1)]
    target_cell: Annotated[str, Field(min_length=1)]
    target_item: EnvironmentalItemFacts | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    target_effect: EnvironmentalMagicEffectFacts | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    target_applications: tuple[SpellApplicationFacts, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    willing_target_id: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    visible_target_id: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    visual_occupants: tuple[VisualTargetFact, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )


class ExplorationMultiSpellCastPayload(EvaluationModel):
    """Select a slotted exploration spell and a bounded list of distinct creatures."""

    kind: Literal["world.cast_spell_many"]
    spell_id: Annotated[str, Field(min_length=1)]
    spell_source_id: Annotated[str, Field(min_length=1)]
    slot_level: Annotated[int, Field(ge=1, le=9)]
    target_ids: Annotated[
        tuple[Annotated[str, Field(min_length=1)], ...],
        Field(min_length=1, max_length=MAX_EXPLORATION_SPELL_TARGETS),
    ]

    @field_validator("target_ids")
    @classmethod
    def unique_targets(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Reject duplicated creatures instead of creating repeated effects."""
        if len(set(value)) != len(value):
            raise ValueError("spell targets must be distinct")
        return value


class ExplorationMultiSpellTarget(EvaluationModel):
    """Bind one selected creature to its position and verified willingness fact."""

    target_id: Annotated[str, Field(min_length=1)]
    cell_id: Annotated[str, Field(min_length=1)]
    willing: bool
    visible: bool = False


class ExplorationMultiSpellPositions(EvaluationModel):
    """Carry Host-verified source and target facts outside the public cast payload."""

    source_cell: Annotated[str, Field(min_length=1)]
    targets: Annotated[
        tuple[ExplorationMultiSpellTarget, ...],
        Field(min_length=1, max_length=MAX_EXPLORATION_SPELL_TARGETS),
    ]


class CheckPayload(CheckRequest):
    """Every adjudication fact is explicit, including intentional nulls."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, revalidate_instances="always"
    )

    skill: Skill | None = Field(...)
    tool: str | None = Field(...)
    dc: Annotated[int, Field(ge=0)] | None = Field(...)
    target_id: str | None = Field(...)
    context: CheckContext = Field(...)
    required_sense: RequiredSense = Field(...)
    social_interaction: bool = Field(...)
    advantage: tuple[AdvantageSource, ...] = Field(...)
    disadvantage: tuple[AdvantageSource, ...] = Field(...)
    redeem_granted_die: GrantedDie | None = Field(...)


class DirectMechanismEffect(EvaluationModel):
    """Effect that must target directly and respects directional cover."""

    kind: Literal["direct"]


class RadialMechanismPulse(EvaluationModel):
    """Pulse reaching all cells within its radius, independently of cover."""

    kind: Literal["radial_pulse"]
    radius_ft: Annotated[int, Field(ge=1)]


type MechanismEffectReach = Annotated[
    DirectMechanismEffect | RadialMechanismPulse, Field(discriminator="kind")
]


class SavePayload(EvaluationModel):
    """Adjudicate one save with optional actor or World-object source and reach.

    The legacy Dexterity cover flag without reach adds partial cover but cannot
    adjudicate total cover. Explicit reach determines whether the effect arrives.
    """

    kind: Literal["rules.save"]
    target_id: Annotated[str, Field(min_length=1)]
    ability: Ability
    dc: Annotated[int, Field(ge=0)]
    advantage: tuple[AdvantageSource, ...]
    disadvantage: tuple[AdvantageSource, ...]
    is_magical: bool
    source_id: Annotated[str, Field(min_length=1)] | None = None
    requires_cover: bool = False
    source_kind: Literal["actor", "world_object"] = Field(
        default="actor", exclude_if=lambda value: value == "actor"
    )
    effect_reach: MechanismEffectReach | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class MechanismSaveSource(EvaluationModel):
    """Trusted host context for a save requested at an admitted mechanism stage."""

    object_id: Annotated[str, Field(min_length=1)]
    source_ref: Annotated[str, Field(pattern=r"^mechanism\.[a-zA-Z0-9_.-]{1,120}$")]
    effect_reach: MechanismEffectReach


class SaveCoverObstacle(EvaluationModel):
    """Directional cover contributed by one current World Object at a ray cell."""

    object_id: Annotated[str, Field(min_length=1)]
    cell: Annotated[str, Field(min_length=1)]
    degree: Literal["half", "three_quarters", "total"]


class SaveGeometryFact(EvaluationModel):
    """Host-fixed positions for the declared source and saving target."""

    source_id: Annotated[str, Field(min_length=1)]
    target_id: Annotated[str, Field(min_length=1)]
    scene_id: Annotated[str, Field(min_length=1)]
    source_cell: Annotated[str, Field(min_length=1)]
    target_cell: Annotated[str, Field(min_length=1)]
    source_kind: Literal["actor", "world_object"] = Field(
        default="actor", exclude_if=lambda value: value == "actor"
    )
    object_cover: tuple[SaveCoverObstacle, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )


class MechanismSaveNotApplicable(EvaluationModel):
    """Propose an effect that missed its triggerer before any saving throw."""

    type: Literal["mechanism_save_not_applicable"] = "mechanism_save_not_applicable"
    target_id: str
    mechanism_object_id: str
    source_ref: str
    reason: Literal["total_cover", "out_of_range"]

    def verify_source(self, request: "RuleEvaluationRequest") -> None:
        """Verify that this outcome belongs to the admitted mechanism save source."""
        source = request.mechanism_save_source
        if (
            source is None
            or self.target_id != request.actor_id
            or self.mechanism_object_id != source.object_id
            or self.source_ref != source.source_ref
            or (self.reason == "total_cover")
            != isinstance(source.effect_reach, DirectMechanismEffect)
        ):
            raise ValueError("outcome differs from admitted mechanism save source")


class SaveNotApplicable(EvaluationModel):
    """An explicit adjudicated effect did not reach the saving actor."""

    type: Literal["save_not_applicable"] = "save_not_applicable"
    target_id: str
    source_id: str
    source_kind: Literal["actor", "world_object"]
    reason: Literal["total_cover", "out_of_range"]

    def verify_source(self, request: "RuleEvaluationRequest") -> None:
        """Check the outcome belongs to the fixed standalone source and reach."""
        payload = request.payload
        fact = request.save_geometry
        if (
            request.operation_kind != "rules.save"
            or request.mechanism_save_source is not None
            or not isinstance(payload, SavePayload)
            or fact is None
            or payload.effect_reach is None
            or self.target_id != request.actor_id
            or self.target_id != payload.target_id
            or self.target_id != fact.target_id
            or self.source_id != payload.source_id
            or self.source_id != fact.source_id
            or self.source_kind != payload.source_kind
            or self.source_kind != fact.source_kind
            or fact.scene_id != request.state_snapshot.scene_state.scene_id
            or (self.reason == "total_cover")
            != isinstance(payload.effect_reach, DirectMechanismEffect)
        ):
            raise ValueError("outcome differs from adjudicated save source and reach")


class RestPayload(EvaluationModel):
    """Describe the requested rest and explicit owned hit-dice spends."""

    kind: Literal["rules.rest"]
    target_id: Annotated[str, Field(min_length=1)]
    rest_type: Literal["short", "long"]
    hit_dice: tuple[HitDieSpend, ...]
    completed_at_tick: Annotated[int, Field(ge=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def unique_spend(self) -> Self:
        """Reject duplicate resource spends within the request."""
        if self.completed_at_tick is not None and self.rest_type != "long":
            raise ValueError("only a Long Rest accepts a completion boundary")
        if len({s.pool_id for s in self.hit_dice}) != len(self.hit_dice):
            raise ValueError("a rest must name each spent Hit Dice pool once")
        return self


class CombatClosePayload(EvaluationModel):
    """No caller-supplied end reason, reward or claimed death."""

    kind: Literal["combat.close"]


class ConfiguredCloseFact(EvaluationModel):
    """A trusted host's verified condition for exactly one fixed combat snapshot."""

    condition_id: Annotated[str, Field(min_length=1, max_length=256)]
    combat_id: Annotated[str, Field(min_length=1)]
    world_version: Annotated[int, Field(ge=0)]
    satisfied: Literal[True]


class CombatIntentPayload(PlayerIntent):
    """Reuse the legacy typed intent vocabulary; admission is evaluator-specific."""

    model_config = ConfigDict(extra="forbid", strict=True, revalidate_instances="always")

    stat_block_action_id: Annotated[str, Field(strict=True, min_length=1)] | None = None
    spell_source_id: Annotated[str, Field(strict=True, min_length=1)] | None = None
    weapon_instance_id: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    target_cell: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class RuleEvaluationRequest(EvaluationModel):
    """Bind a typed operation to fixed mechanical inputs, rules identity and explicit RNG."""

    schema_version: EvaluationVersion
    session_id: Annotated[str, Field(min_length=1)]
    command_id: Annotated[str, Field(min_length=1)]
    operation_kind: Literal[
        "combat.intent",
        "rules.check",
        "combat.close",
        "combat.item",
        "rules.save",
        "rules.rest",
        "world.use_item",
        "world.cast_spell",
        "world.cast_spell_many",
        "world.cast_activity",
    ]
    actor_id: Annotated[str, Field(min_length=1)]
    payload: (
        CombatIntentPayload
        | CheckPayload
        | CombatClosePayload
        | ItemUsePayload
        | ExplorationItemUsePayload
        | ExplorationSpellCastPayload
        | ExplorationMultiSpellCastPayload
        | ExplorationCastActivityPayload
        | ExplorationEnvironmentalSpellCastPayload
        | SavePayload
        | RestPayload
    )
    state_snapshot: StateSnapshot
    ruleset_binding: RulesetBinding
    rng_context: RNGContext
    configured_close: ConfiguredCloseFact | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    spell_positions: ExplorationSpellPositions | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    multi_spell_positions: ExplorationMultiSpellPositions | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    spell_end_facts: SpellEndFacts | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    item_area_facts: ExplorationItemAreaFacts | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    independent_condition: IndependentConditionSelection | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    creature_sight_facts: tuple[CreatureSightFact, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    faerie_fire_visual_facts: tuple[AttackVisualEffectFact, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    save_geometry: SaveGeometryFact | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    mechanism_save_source: MechanismSaveSource | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    save_roll_bonus: RollBonusFact | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def save_roll_bonus_scope(self) -> Self:
        """Scope indexed bonus dice to an ordinary save, holder and request protocol."""
        indexed = self.schema_version == SAVE_ROLL_BONUS_SCHEMA_VERSION
        if indexed and (self.operation_kind != "rules.save" or self.mechanism_save_source):
            raise ValueError("indexed roll bonus requires an ordinary save")
        fact = self.save_roll_bonus
        if fact is not None and (
            not indexed or fact.holder_id != self.actor_id or fact.use != "save"
        ):
            raise ValueError("save bonus dice do not cover the requested holder and use")
        return self

    @model_validator(mode="after")
    def configured_close_scope(self) -> Self:
        """Bind a host-verified close fact to this exact combat input."""
        if self.configured_close is not None and (
            self.operation_kind != "combat.close"
            or not isinstance(self.state_snapshot, CombatSnapshot)
            or self.configured_close.combat_id != self.state_snapshot.combat_state.combat_id
            or self.configured_close.world_version != self.state_snapshot.world_version
        ):
            raise ValueError("configured close must match its fixed combat snapshot")
        return self

    @model_validator(mode="after")
    def save_geometry_scope(self) -> Self:
        """Keep directional save facts out of unrelated rule operations."""
        if (
            self.save_geometry is not None or self.mechanism_save_source is not None
        ) and self.operation_kind != "rules.save":
            raise ValueError("save geometry requires a standalone saving throw")
        source = self.mechanism_save_source
        if source is not None and (
            not isinstance(self.payload, SavePayload)
            or self.payload.source_id != source.object_id
            or self.payload.ability != "dex"
            or self.payload.target_id != self.actor_id
            or not self.payload.requires_cover
            or self.payload.source_kind != "actor"
            or self.payload.effect_reach is not None
        ):
            raise ValueError("mechanism context requires its exact Dexterity save")
        return self

    def without_spell_ends(self) -> Self:
        """Return the native cast request after checking the extension's scope."""
        facts = self.spell_end_facts
        if self.schema_version != SPELL_TERMINATION_SCHEMA_VERSION or facts is None:
            raise ValueError("evaluation/37 requires exact spell end facts")
        if (
            self.operation_kind
            not in {
                "world.cast_spell",
                "world.cast_spell_many",
                "world.use_item",
                "world.cast_activity",
            }
            or self.state_snapshot.snapshot_schema_version != "engine-snapshot/20"
            or any(
                fact.effect.target_id != self.actor_id
                or fact.effect not in self.state_snapshot.effect_states
                for fact in facts.applications
            )
        ):
            raise ValueError("evaluation/37 requires cast-actor facts from the fixed snapshot")
        return type(self).model_validate(
            self.model_copy(
                update={"schema_version": facts.cast_schema_version, "spell_end_facts": None}
            )
        )

    @field_validator("payload", mode="before")
    @classmethod
    def strict_check_payload(cls, value: object, info: ValidationInfo) -> object:
        """Restore and validate the operation's closed check payload."""
        if info.mode == "json" and info.data.get("operation_kind") == "world.cast_spell_many":
            return ExplorationMultiSpellCastPayload.model_validate_json(to_json(value))
        if info.mode == "json" and info.data.get("operation_kind") == "world.use_item":
            return ExplorationItemUsePayload.model_validate_json(to_json(value))
        if info.mode == "json" and info.data.get("operation_kind") == "combat.intent":
            return CombatIntentPayload.model_validate_json(to_json(value))
        if info.data.get("operation_kind") == "rules.rest":
            if info.mode == "json":
                return RestPayload.model_validate_json(to_json(value))
            return RestPayload.model_validate(value)
        if info.data.get("operation_kind") == "rules.save":
            if info.mode == "json":
                return SavePayload.model_validate_json(to_json(value))
            return SavePayload.model_validate(value)
        if info.data.get("operation_kind") == "rules.check":
            # Preserve strict adjudication types before validating the payload union.
            if info.mode == "json":
                return CheckPayload.model_validate_json(to_json(value))
            return CheckPayload.model_validate(value)
        return value

    @model_validator(mode="after")
    def operation_payload(self) -> Self:  # noqa: C901 - validates the versioned operation union
        """Require the payload type and shape matching the operation tag."""
        if self.session_id != self.state_snapshot.session_id:
            raise ValueError("request and snapshot session identities differ")
        self._validate_creature_sight_facts()
        if self.faerie_fire_visual_facts is not None and (
            self.schema_version != ATTACK_RESOLUTION_SCHEMA_VERSION
            or self.operation_kind != "combat.intent"
            or not isinstance(self.payload, CombatIntentPayload)
            or self.payload.intent_type != "attack"
        ):
            raise ValueError("Faerie Fire visual facts require evaluation/49 attack")
        if self.schema_version == SPELL_TERMINATION_SCHEMA_VERSION:
            self.without_spell_ends()
            return self
        if self.spell_end_facts is not None:
            raise ValueError("spell end facts require evaluation/37")
        version_pairs = {
            "engine-evaluation/24": "engine-snapshot/17",
            "engine-evaluation/25": "engine-snapshot/18",
            "engine-evaluation/26": "engine-snapshot/19",
            "engine-evaluation/27": "engine-snapshot/20",
            "engine-evaluation/28": "engine-snapshot/20",
            "engine-evaluation/29": "engine-snapshot/20",
            "engine-evaluation/30": "engine-snapshot/20",
            ATTACK_RESOLUTION_SCHEMA_VERSION: "engine-snapshot/20",
            SAVE_ROLL_BONUS_SCHEMA_VERSION: "engine-snapshot/20",
            ENVIRONMENTAL_SPELL_SCHEMA_VERSION: "engine-snapshot/20",
            FOG_CLOUD_SCHEMA_VERSION: "engine-snapshot/20",
            FAERIE_FIRE_SCHEMA_VERSION: "engine-snapshot/20",
            CHARGED_ITEM_SCHEMA_VERSION: "engine-snapshot/20",
            STAFF_CAST_SCHEMA_VERSION: "engine-snapshot/20",
            MULTI_SPELL_SCHEMA_VERSION: "engine-snapshot/20",
            WARD_SPELL_SCHEMA_VERSION: "engine-snapshot/20",
            SPATIAL_EFFECT_END_SCHEMA_VERSION: "engine-snapshot/20",
            DISPEL_MAGIC_SCHEMA_VERSION: "engine-snapshot/20",
            MATERIAL_SPELL_SCHEMA_VERSION: "engine-snapshot/20",
            CONDITION_CHOICE_SCHEMA_VERSION: "engine-snapshot/20",
            CAST_ACTIVITY_SCHEMA_VERSION: "engine-snapshot/20",
            IDENTIFY_ACTIVITY_SCHEMA_VERSION: "engine-snapshot/20",
        }
        if self.state_snapshot.snapshot_schema_version != version_pairs[self.schema_version]:
            raise ValueError("evaluation and snapshot versions differ")
        self._validate_cast_facts()
        if self._validate_versioned_operation():
            return self
        if self.spell_positions is not None and self.spell_positions.target_item is not None:
            raise ValueError("item facts require evaluation/31 and a spatial world spell")
        if self.operation_kind == "rules.rest":
            if not isinstance(self.payload, RestPayload) or self.payload.target_id != self.actor_id:
                raise ValueError("rules.rest requires the actual resting actor")
            return self
        if self.operation_kind == "rules.save":
            if not isinstance(self.payload, SavePayload) or self.payload.target_id != self.actor_id:
                raise ValueError("rules.save requires the real saving actor as target")
            return self
        if self.operation_kind == "combat.item":
            if not isinstance(self.payload, ItemUsePayload) or not isinstance(
                self.state_snapshot, CombatSnapshot
            ):
                raise ValueError("combat.item requires a typed item payload and combat snapshot")
            return self
        if self.operation_kind == "world.use_item":
            if (
                self.schema_version not in {"engine-evaluation/28", "engine-evaluation/30"}
                or not isinstance(self.payload, ExplorationItemUsePayload)
                or not isinstance(self.state_snapshot, NonCombatSnapshot)
            ):
                raise ValueError(
                    "world.use_item requires evaluation/28 or /30 and a noncombat item request"
                )
            return self
        if self.operation_kind == "world.cast_spell":
            self._validate_creature_spell()
            return self
        if self.operation_kind == "combat.intent":
            if not isinstance(self.payload, CombatIntentPayload):
                raise ValueError("combat.intent requires a typed combat payload")
            if self.payload.target_cell is not None and (
                self.schema_version != ATTACK_RESOLUTION_SCHEMA_VERSION
                or self.payload.intent_type != "attack"
                or self.payload.target_id is not None
            ):
                raise ValueError("target_cell requires a position attack on evaluation/49")
            if not isinstance(self.state_snapshot, CombatSnapshot):
                raise ValueError("combat.intent requires a combat snapshot")
            if self.payload.source_id is not None and self.payload.source_id != self.actor_id:
                raise ValueError("payload source_id differs from actor_id")
        elif self.operation_kind == "combat.close":
            if not isinstance(self.payload, CombatClosePayload) or not isinstance(
                self.state_snapshot, CombatSnapshot
            ):
                raise ValueError("combat.close requires a closure payload and combat snapshot")
        elif not isinstance(self.payload, CheckPayload) or self.payload.actor_id != self.actor_id:
            raise ValueError("rules.check requires a matching actor and explicit adjudication")
        return self

    def _validate_creature_sight_facts(self) -> None:
        """Bind supplied relationships to the check roller or attack roster."""
        if not self.creature_sight_facts:
            return
        check = self.operation_kind == "rules.check" and isinstance(
            self.state_snapshot, NonCombatSnapshot
        )
        attack = (
            self.operation_kind == "combat.intent"
            and isinstance(self.state_snapshot, CombatSnapshot)
            and isinstance(self.payload, CombatIntentPayload)
            and self.payload.intent_type == "attack"
        )
        if not (check or attack):
            raise ValueError("creature sight facts require a check or attack")
        roller = next(
            (a for a in self.state_snapshot.character_states if a.entity_id == self.actor_id), None
        )
        if roller is None or len(self.creature_sight_facts) > (
            len(roller.conditions)
            if check
            else len(self.state_snapshot.character_states)
            + len(roller.conditions)
            + (2 if self.schema_version == ATTACK_RESOLUTION_SCHEMA_VERSION else 0)
        ):
            raise ValueError("creature sight facts exceed this roll's dependencies")
        needs = {fact.need for fact in self.creature_sight_facts}
        roster = {actor.entity_id for actor in self.state_snapshot.character_states}
        if len(needs) != len(self.creature_sight_facts) or any(
            need.observer_id != self.actor_id if check else (need.observer_id not in roster)
            for need in needs
        ):
            raise ValueError("creature sight facts must name unique relevant pairs")

    def _validate_cast_facts(self) -> None:
        """Bind the extra cast facts to their supported operation and selection."""
        if self.independent_condition is not None and (
            self.schema_version != CONDITION_CHOICE_SCHEMA_VERSION
            or self.operation_kind != "world.cast_spell"
        ):
            raise ValueError("independent condition selection requires evaluation/45")
        positions = self.spell_positions
        if (
            positions is not None
            and positions.visible_target_id is not None
            and not (
                self.schema_version == DISPEL_MAGIC_SCHEMA_VERSION
                and isinstance(self.payload, ExplorationEnvironmentalSpellCastPayload)
                and isinstance(self.payload.target, EnvironmentalCreatureTarget)
                and positions.visible_target_id == self.payload.target.target_id
            )
            and (
                type(self.payload) is not ExplorationSpellCastPayload
                or self.payload.spell_id != "healing-word"
                or self.payload.material_instance_id is not None
                or positions.visible_target_id != self.payload.target_id
            )
        ):
            raise ValueError("verified visibility must match the selected Healing Word creature")
        if self.schema_version == STAFF_CAST_SCHEMA_VERSION:
            return
        if isinstance(self.payload, ExplorationItemUsePayload):
            if self.payload.cast_level is not None:
                raise ValueError("explicit item cast level requires evaluation/41")
            if self.payload.area_target is not None:
                raise ValueError("area item casts require evaluation/41")
        if self.item_area_facts is not None:
            raise ValueError("area item casts require evaluation/41")

    def _validate_versioned_operation(self) -> bool:
        """Validate specialist evaluation schemas and reject misplaced spatial facts."""
        if (
            self.schema_version in (CAST_ACTIVITY_SCHEMA_VERSION, IDENTIFY_ACTIVITY_SCHEMA_VERSION)
            or self.operation_kind == "world.cast_activity"
        ):
            if (
                self.schema_version
                not in (CAST_ACTIVITY_SCHEMA_VERSION, IDENTIFY_ACTIVITY_SCHEMA_VERSION)
                or self.operation_kind != "world.cast_activity"
                or not isinstance(self.payload, ExplorationCastActivityPayload)
                or not isinstance(self.state_snapshot, NonCombatSnapshot)
                or self.state_snapshot.combat_setup is not None
                or self.spell_positions is not None
                or self.multi_spell_positions is not None
            ):
                raise ValueError("casting activity evaluation requires a scoped noncombat snapshot")
            identifying = self.schema_version == IDENTIFY_ACTIVITY_SCHEMA_VERSION
            if identifying != (self.payload.identify is not None) or identifying != (
                self.payload.spell_id == IDENTIFY_SPELL_ID
            ):
                raise ValueError("evaluation/40 requires the selected Identify object and material")
            return True
        if self.schema_version in (SPATIAL_EFFECT_END_SCHEMA_VERSION, DISPEL_MAGIC_SCHEMA_VERSION):
            self._validate_environmental_spell()
            return True
        if self.spell_positions is not None and (
            self.spell_positions.target_effect is not None
            or self.spell_positions.target_applications
        ):
            raise ValueError("spatial effect target facts require evaluation/34")
        if self.schema_version == MATERIAL_SPELL_SCHEMA_VERSION:
            if self.operation_kind != "world.cast_spell" or (
                self.spell_positions is not None and self.spell_positions.target_item is not None
            ):
                raise ValueError("evaluation/35 requires a creature spell with a selected material")
            self._validate_creature_spell()
            return True
        if self.schema_version == CONDITION_CHOICE_SCHEMA_VERSION:
            if self.operation_kind != "world.cast_spell":
                raise ValueError("evaluation/45 requires a creature spell and selected condition")
            self._validate_creature_spell()
            return True
        if self.schema_version == MULTI_SPELL_SCHEMA_VERSION:
            self._validate_multi_spell()
            return True
        if self.schema_version == WARD_SPELL_SCHEMA_VERSION:
            self._validate_ward_spell()
            return True
        if self.multi_spell_positions is not None or self.operation_kind == "world.cast_spell_many":
            raise ValueError("multi-target spell facts require evaluation/33")
        if self.schema_version in (CHARGED_ITEM_SCHEMA_VERSION, STAFF_CAST_SCHEMA_VERSION):
            self._validate_charged_item()
            return True
        if self.spell_positions is not None and self.operation_kind != "world.cast_spell":
            raise ValueError("spell positions require world.cast_spell")
        if self.schema_version in (
            ENVIRONMENTAL_SPELL_SCHEMA_VERSION,
            FOG_CLOUD_SCHEMA_VERSION,
            FAERIE_FIRE_SCHEMA_VERSION,
        ):
            self._validate_environmental_spell()
            return True
        return False

    def _validate_multi_spell(self) -> None:
        """Match ordered selections to independent trusted target facts."""
        positions = self.multi_spell_positions
        if (
            self.operation_kind != "world.cast_spell_many"
            or not isinstance(self.payload, ExplorationMultiSpellCastPayload)
            or not isinstance(self.state_snapshot, NonCombatSnapshot)
            or self.state_snapshot.combat_setup is not None
            or self.spell_positions is not None
            or positions is None
            or tuple(target.target_id for target in positions.targets) != self.payload.target_ids
            or any(
                target.target_id == self.actor_id
                and (target.cell_id != positions.source_cell or not target.willing)
                for target in positions.targets
            )
        ):
            raise ValueError("evaluation/33 requires matching exploration spell target facts")

    def _validate_ward_spell(self) -> None:
        """Associate each selected ward target with fixed, ordered creature placement."""
        positions = self.multi_spell_positions
        if (
            self.operation_kind != "world.cast_spell"
            or not isinstance(self.payload, ExplorationSpellCastPayload)
            or self.payload.target_ids is None
            or not isinstance(self.state_snapshot, NonCombatSnapshot)
            or self.state_snapshot.combat_setup is not None
            or self.spell_positions is not None
            or positions is None
            or tuple(target.target_id for target in positions.targets) != self.payload.target_ids
            or any(
                target.willing for target in positions.targets if target.target_id != self.actor_id
            )
        ):
            raise ValueError("evaluation/48 requires matching fixed ward target facts")

    def _validate_charged_item(self) -> None:
        """Require an exploration charged cast with only creature position facts."""
        if (
            self.operation_kind != "world.use_item"
            or not isinstance(self.payload, ExplorationItemUsePayload)
            or not isinstance(self.state_snapshot, NonCombatSnapshot)
            or self.state_snapshot.combat_setup is not None
        ):
            raise ValueError(
                "evaluation/32 or /41 requires a noncombat item cast without pending combat"
            )
        positions, area, facts = (
            self.spell_positions,
            self.payload.area_target,
            self.item_area_facts,
        )
        if positions is not None and (
            positions.target_item is not None or positions.willing_target_id is not None
        ):
            raise ValueError("charged item casts accept only creature positions")
        if area is None:
            if facts is not None:
                raise ValueError("a creature item target cannot supply area facts")
        elif (
            positions is not None
            or facts is None
            or facts.visible_center_cell != area.center_cell
            or facts.target_cells.keys() != set(area.target_ids)
            or facts.target_cells.get(self.actor_id, facts.source_cell) != facts.source_cell
        ):
            raise ValueError("item area must match the trusted center and creature positions")

    def _validate_creature_spell(self) -> None:
        """Require a noncombat creature cast and bind any willingness to its target."""
        if (
            self.schema_version
            not in {
                "engine-evaluation/29",
                "engine-evaluation/30",
                MATERIAL_SPELL_SCHEMA_VERSION,
                CONDITION_CHOICE_SCHEMA_VERSION,
            }
            or not isinstance(self.payload, ExplorationSpellCastPayload)
            or self.payload.target_ids is not None
            or not isinstance(self.state_snapshot, NonCombatSnapshot)
            or self.state_snapshot.combat_setup is not None
        ):
            raise ValueError(
                "world.cast_spell requires evaluation/29, /30 or /35 and a noncombat spell request"
            )
        if (self.payload.material_instance_id is not None) != (
            self.schema_version == MATERIAL_SPELL_SCHEMA_VERSION
        ):
            raise ValueError("an explicit spell material requires evaluation/35")
        if self.payload.has_condition_choice != (
            self.schema_version == CONDITION_CHOICE_SCHEMA_VERSION
        ):
            raise ValueError("a selected condition requires evaluation/45")
        selection = self.independent_condition
        if (selection is None) != (self.payload.selected_condition_id is None):
            raise ValueError("exact condition selection requires authorized target facts")
        if selection is not None:
            target = next(
                (
                    actor
                    for actor in self.state_snapshot.character_states
                    if actor.entity_id == self.payload.target_id
                ),
                None,
            )
            if (
                selection.condition_id != self.payload.selected_condition_id
                or selection.target_id != self.payload.target_id
                or target is None
                or selection.index >= len(target.conditions)
                or target.conditions[selection.index].source_effect_id is not None
            ):
                raise ValueError("independent condition selection differs from the fixed target")
        positions = self.spell_positions
        if (
            positions is not None
            and positions.willing_target_id is not None
            and positions.willing_target_id != self.payload.target_id
        ):
            raise ValueError("verified willingness must match the spell's target_id")

    def _validate_environmental_spell(self) -> None:
        """Bind placement or existing-effect selection to the corresponding fixed facts."""
        positions = self.spell_positions
        if (
            self.operation_kind != "world.cast_spell"
            or not isinstance(self.payload, ExplorationEnvironmentalSpellCastPayload)
            or not isinstance(self.state_snapshot, NonCombatSnapshot)
            or self.state_snapshot.combat_setup is not None
            or positions is None
        ):
            raise ValueError(
                "spatial spell requires a noncombat world request without pending combat"
            )
        if positions.willing_target_id is not None:
            raise ValueError("verified willingness requires a creature spell target")
        target = self.payload.target
        if self.schema_version == FAERIE_FIRE_SCHEMA_VERSION:
            if (
                self.payload.spell_id != "faerie-fire"
                or not isinstance(target, EnvironmentalPointTarget)
                or positions.target_cell != target.cell_id
                or positions.target_item is not None
                or positions.target_effect is not None
                or positions.target_applications
                or positions.visible_target_id is not None
                or len({(o.target_kind, o.target_id) for o in positions.visual_occupants})
                != len(positions.visual_occupants)
            ):
                raise ValueError("evaluation/47 requires exact placed cube occupants")
            return
        if positions.visual_occupants:
            raise ValueError("visual occupants require evaluation/47")
        if self.schema_version == DISPEL_MAGIC_SCHEMA_VERSION:
            if self.payload.spell_id != "dispel-magic" or positions.target_item is not None:
                raise ValueError("evaluation/42 requires Dispel Magic and exact target facts")
            if isinstance(target, EnvironmentalCreatureTarget):
                if (
                    positions.target_effect is not None
                    or positions.visible_target_id != target.target_id
                    or not any(
                        a.entity_id == target.target_id
                        for a in self.state_snapshot.character_states
                    )
                    or any(
                        a.effect.target_id != target.target_id
                        for a in positions.target_applications
                    )
                    or len({a.identity for a in positions.target_applications})
                    != len(positions.target_applications)
                ):
                    raise ValueError("evaluation/42 creature facts differ from selected target")
            elif isinstance(target, EnvironmentalMagicEffectTarget):
                if (
                    positions.target_applications
                    or positions.target_effect is None
                    or positions.target_effect.effect_id != target.effect_id
                    or positions.target_effect.cell_id != positions.target_cell
                ):
                    raise ValueError("evaluation/42 spatial facts differ from selected effect")
            else:
                raise ValueError("evaluation/42 requires a creature or spatial effect")
        elif self.schema_version == SPATIAL_EFFECT_END_SCHEMA_VERSION:
            effect = positions.target_effect
            if (
                not isinstance(target, EnvironmentalMagicEffectTarget)
                or positions.target_item is not None
                or positions.target_applications
                or effect is None
                or effect.effect_id != target.effect_id
                or effect.cell_id != positions.target_cell
                or effect.anchor_item_id is not None
            ):
                raise ValueError(
                    "evaluation/34 requires the selected effect's fixed identity and cell"
                )
        elif isinstance(target, (EnvironmentalMagicEffectTarget, EnvironmentalCreatureTarget)):
            raise ValueError("a spatial effect target requires evaluation/34")
        elif isinstance(target, EnvironmentalPointTarget):
            if positions.target_item is not None or positions.target_cell != target.cell_id:
                raise ValueError("fixed point must match the supplied target cell")
        elif isinstance(target, EnvironmentalItemTarget) and (
            positions.target_item is None or positions.target_item.item_id != target.item_id
        ):
            raise ValueError("item target must match the supplied fixed item facts")


class ReadVersion(EvaluationModel):
    """Identify the fixed world version consumed by evaluation."""

    kind: Literal["world", "actor", "combat", "scene", "effects", "history"]
    ref: Annotated[str, Field(min_length=1)]
    version: Annotated[int, Field(ge=0)]


class RuleError(EvaluationModel):
    """Carry a structured reason for a rejected or unsupported rules operation."""

    code: Annotated[str, Field(min_length=1)]
    reason: Annotated[str, Field(min_length=1)]


class PreflightChoice(EvaluationModel):
    """Describe a required explicit choice before mechanical resolution can proceed."""

    kind: Literal["attack.weapon"]
    actor_id: Annotated[str, Field(min_length=1)]
    allowed_weapon_ids: Annotated[tuple[str, ...], Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    allowed_weapon_instance_ids: Annotated[tuple[str, ...], Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def unique_options(self) -> Self:
        """Reject duplicate option identities."""
        if (self.allowed_weapon_ids is None) == (self.allowed_weapon_instance_ids is None):
            raise ValueError("supply exactly one weapon identity vocabulary")
        options = self.allowed_weapon_ids or self.allowed_weapon_instance_ids or ()
        if any(not option for option in options) or len(set(options)) != len(options):
            raise ValueError("choice options must be nonempty and unique")
        return self


ProposedEvents = tuple[
    Annotated[
        CombatEvent | ObjectIdentified | MechanismSaveNotApplicable | SaveNotApplicable,
        Field(discriminator="type"),
    ],
    ...,
]


class CheckAdjudicationChoice(EvaluationModel):
    """Request missing check adjudication fields without drawing RNG."""

    kind: Literal["check.adjudication"]
    actor_id: Annotated[str, Field(min_length=1)]
    required_fields: tuple[Literal["dc"]]


class SpellWillingnessChoice(EvaluationModel):
    """Identify the caster and creature whose willingness the host must establish."""

    kind: Literal["spell.target_willingness"]
    actor_id: Annotated[str, Field(min_length=1)]
    target_id: Annotated[str, Field(min_length=1)]


class MultiSpellWillingnessChoice(EvaluationModel):
    """Name every selected creature whose willingness is still unknown."""

    kind: Literal["spell.targets_willingness"]
    actor_id: Annotated[str, Field(min_length=1)]
    target_ids: Annotated[
        tuple[Annotated[str, Field(min_length=1)], ...],
        Field(min_length=1, max_length=MAX_EXPLORATION_SPELL_TARGETS),
    ]


class RuleEvaluationResult(EvaluationModel):
    """Return uncommitted Delta/events/RNG and an optional detached terminal candidate."""

    schema_version: EvaluationVersion
    session_id: Annotated[str, Field(min_length=1)]
    command_id: Annotated[str, Field(min_length=1)]
    input_world_version: Annotated[int, Field(ge=0)]
    input_ruleset_binding: RulesetBinding
    status: Literal["accepted", "rejected", "needs_choice", "unsupported"]
    read_set: tuple[ReadVersion, ...]
    state_delta: StateDelta | None
    proposed_events: ProposedEvents
    stage_facts: EventStageFacts | None
    rng_transition: RNGTransition | None
    choice: (
        PreflightChoice
        | CheckAdjudicationChoice
        | SpellWillingnessChoice
        | MultiSpellWillingnessChoice
        | None
    )
    error: RuleError | None
    candidate_state: CombatSnapshot | None = Field(default=None, exclude=True)

    @field_validator("proposed_events", mode="before")
    @classmethod
    def closed_event_fields(cls, value: object) -> object:
        """Reject event payload fields outside the declared event model."""
        if isinstance(value, (list, tuple)):
            event_models: tuple[type[BaseModel], ...] = (
                *ALL_COMBAT_EVENT_TYPES,
                ObjectIdentified,
                MechanismSaveNotApplicable,
                SaveNotApplicable,
            )
            kinds = {
                model.model_fields["type"].default: set(model.model_fields)
                for model in event_models
            }
            for event in value:
                if isinstance(event, dict) and set(event) - kinds.get(event.get("type"), set()):
                    raise ValueError("unknown proposed event field or authoritative event identity")
            return tuple(value)
        return value

    @model_validator(mode="after")
    def status_fields(self) -> Self:
        """Require result fields to agree with accepted, choice or refusal status."""
        if len({(read.kind, read.ref) for read in self.read_set}) != len(self.read_set):
            raise ValueError("duplicate read-set entry")
        if self.status == "accepted":
            if self.state_delta is None or self.rng_transition is None or self.stage_facts is None:
                raise ValueError("accepted requires delta, RNG transition and stage coverage")
            if self.stage_facts.coverage == "complete" and len(self.proposed_events) != len(
                self.stage_facts.event_references
            ):
                raise ValueError("stage references differ from actual proposed_events")
            if self.choice is not None or self.error is not None:
                raise ValueError("accepted forbids choice/error")
            if self.state_delta.expected_world_version != self.input_world_version:
                raise ValueError("delta and result world versions differ")
            if self.schema_version == SPELL_TERMINATION_SCHEMA_VERSION:
                return self
            if self.schema_version != DISPEL_MAGIC_SCHEMA_VERSION and any(
                isinstance(op, WorldSpellEnd) for op in self.state_delta.operations
            ):
                raise ValueError("spell end operations require evaluation/37")
            creations = sum(
                isinstance(op, CombatEffectCreate) for op in self.state_delta.operations
            )
            if creations and (self.schema_version != "engine-evaluation/30" or creations != 1):
                raise ValueError("one combat effect creation requires evaluation/30")
            environmental = sum(
                isinstance(op, WorldEnvironmentalEffectCreate) for op in self.state_delta.operations
            )
            if environmental != int(
                self.schema_version
                in (ENVIRONMENTAL_SPELL_SCHEMA_VERSION, FOG_CLOUD_SCHEMA_VERSION)
            ):
                raise ValueError(
                    "spatial creation schema requires exactly one environmental effect creation"
                )
            visual = sum(
                isinstance(op, WorldVisualEffectCreate) for op in self.state_delta.operations
            )
            if visual != int(self.schema_version == FAERIE_FIRE_SCHEMA_VERSION):
                raise ValueError("evaluation/47 requires exactly one visual effect creation")
            spatial_ends = sum(
                isinstance(op, WorldEnvironmentalEffectEnd) for op in self.state_delta.operations
            )
            if self.schema_version == DISPEL_MAGIC_SCHEMA_VERSION:
                if spatial_ends > 1 or (
                    spatial_ends
                    and any(isinstance(op, WorldSpellEnd) for op in self.state_delta.operations)
                ):
                    raise ValueError("evaluation/42 mixes target types")
            elif spatial_ends != int(self.schema_version == SPATIAL_EFFECT_END_SCHEMA_VERSION):
                raise ValueError("evaluation/34 requires exactly one spatial effect end")
            casting_begins = sum(
                isinstance(op, WorldCastActivityBegin) for op in self.state_delta.operations
            )
            if casting_begins and (
                self.schema_version
                not in (CAST_ACTIVITY_SCHEMA_VERSION, IDENTIFY_ACTIVITY_SCHEMA_VERSION)
                or casting_begins != 1
            ):
                raise ValueError(
                    "one casting start proposal requires a casting activity evaluation"
                )
            if (
                any(event.type == "object_identified" for event in self.proposed_events)
                and self.schema_version != IDENTIFY_ACTIVITY_SCHEMA_VERSION
            ):
                raise ValueError("object identification requires evaluation/40")
            material_uses = sum(
                isinstance(op, SpellMaterialConsume) for op in self.state_delta.operations
            )
            if material_uses != int(self.schema_version == MATERIAL_SPELL_SCHEMA_VERSION):
                raise ValueError("evaluation/35 requires exactly one spell material consumption")
        else:
            if (
                self.state_delta is not None
                or self.proposed_events
                or self.rng_transition is not None
                or self.stage_facts is not None
            ):
                raise ValueError("non-accepted result cannot carry mechanical results")
            if self.status == "needs_choice":
                if self.choice is None or self.error is not None:
                    raise ValueError("needs_choice requires choice and forbids error")
            elif self.error is None or self.choice is not None:
                raise ValueError("rejected/unsupported require error and forbid choice")
        return self

    @model_validator(mode="after")
    def validate_no_save_outcome(self) -> Self:
        """A no-save outcome is the sole proposal and carries no state changes."""
        if any(
            isinstance(event, (MechanismSaveNotApplicable, SaveNotApplicable))
            for event in self.proposed_events
        ) and (
            len(self.proposed_events) != 1
            or self.state_delta is None
            or self.state_delta.operations
            or self.rng_transition is None
            or self.rng_transition.state_changed
        ):
            raise ValueError("non-applicable save cannot draw or propose changes")
        return self

    def without_spell_ends(
        self, request: RuleEvaluationRequest, *, loader: AssetLoader | None = None
    ) -> Self:
        """Validate and remove exact terminal operations with the bound asset loader."""
        base = request.without_spell_ends()
        facts = request.spell_end_facts
        assert facts is not None
        state_delta = self.state_delta
        if state_delta is not None:
            ends = spell_cast_ends(request.actor_id, self.proposed_events, facts.applications)
            operations = state_delta.operations
            dispelled = {
                op.expected.identity
                for op in operations
                if isinstance(op, WorldSpellEnd) and op.reason == "dispelled"
            }
            ends = tuple(end for end in ends if end.expected.identity not in dispelled)
            if ends and operations[-len(ends) :] != ends:
                raise ValueError("spell end operations differ from fixed facts and cast evidence")
            if ends:
                state_delta = state_delta.model_copy(
                    update={"operations": operations[: -len(ends)]}
                )
        result = type(self).model_validate(
            self.model_copy(
                update={"schema_version": base.schema_version, "state_delta": state_delta}
            )
        )
        result.verify_request(base, loader=loader)
        return result

    def verify_request(  # noqa: C901
        self, request: RuleEvaluationRequest, *, loader: AssetLoader | None = None
    ) -> None:
        """Validate the fixed request and, when supplied, its bound asset definitions."""
        if (
            self.schema_version,
            self.session_id,
            self.command_id,
            self.input_world_version,
            self.input_ruleset_binding,
        ) != (
            request.schema_version,
            request.session_id,
            request.command_id,
            request.state_snapshot.world_version,
            request.ruleset_binding,
        ):
            raise ValueError("result does not match request identity/version/binding")
        for event in self.proposed_events:
            if isinstance(event, (MechanismSaveNotApplicable, SaveNotApplicable)):
                event.verify_source(request)
        if request.schema_version == SPELL_TERMINATION_SCHEMA_VERSION:
            self.without_spell_ends(request, loader=loader)
            return
        if isinstance(self.choice, SpellWillingnessChoice):
            positions = request.spell_positions
            if (
                request.operation_kind != "world.cast_spell"
                or not isinstance(request.payload, ExplorationSpellCastPayload)
                or self.choice.actor_id != request.actor_id
                or self.choice.target_id != request.payload.target_id
                or self.choice.target_id == request.actor_id
                or positions is None
                or positions.willing_target_id is not None
            ):
                raise ValueError("spell willingness choice must match an unverified cast target")
        if request.schema_version in (
            CAST_ACTIVITY_SCHEMA_VERSION,
            IDENTIFY_ACTIVITY_SCHEMA_VERSION,
        ):
            from dnd5e_engine.evaluation_cast_activity import verify_cast_activity

            verify_cast_activity(self, request)
        if request.schema_version == MULTI_SPELL_SCHEMA_VERSION:
            from dnd5e_engine.evaluation_multi_spells import verify_multi_spell_cast

            verify_multi_spell_cast(self, request)
        elif isinstance(self.choice, MultiSpellWillingnessChoice):
            raise ValueError("multi-target willingness choice requires evaluation/33")
        if request.schema_version == WARD_SPELL_SCHEMA_VERSION:
            from dnd5e_engine.evaluation_ward_spells import verify_ward_cast

            verify_ward_cast(self, request, loader=loader)
        if self.state_delta is not None:
            from dnd5e_engine.evaluation_haste_delta import (
                EffectFollowUpCreate,
                HasteGraphCreate,
                verify_haste_creation,
            )
            from dnd5e_engine.evaluation_speed_effects import verify_speed_effect_creation

            if request.schema_version in (
                ENVIRONMENTAL_SPELL_SCHEMA_VERSION,
                FOG_CLOUD_SCHEMA_VERSION,
                FAERIE_FIRE_SCHEMA_VERSION,
                SPATIAL_EFFECT_END_SCHEMA_VERSION,
                DISPEL_MAGIC_SCHEMA_VERSION,
            ):
                from dnd5e_engine.evaluation_environmental_spells import verify_environmental_cast

                verify_environmental_cast(self, request, loader)

            if request.schema_version in (CHARGED_ITEM_SCHEMA_VERSION, STAFF_CAST_SCHEMA_VERSION):
                from dnd5e_engine.evaluation_charged_item import verify_charged_item_cast

                verify_charged_item_cast(self, request)

            if isinstance(request.payload, RestPayload):
                from dnd5e_engine.evaluation_rest import verify_rest_effect_end

                verify_rest_effect_end(self, request, loader)
            for operation in self.state_delta.operations:
                if isinstance(operation, WorldRestEffectEnd):
                    if request.operation_kind != "rules.rest":
                        raise ValueError("only a Long Rest can end rest-bound effects")
                elif isinstance(operation, HasteGraphCreate):
                    if request.schema_version != "engine-evaluation/30":
                        raise ValueError("Haste creation requires evaluation/30")
                    verify_haste_creation(operation, request, self._combat_events())
                elif isinstance(operation, EffectFollowUpCreate):
                    if request.schema_version not in {
                        "engine-evaluation/30",
                        "engine-evaluation/49",
                    }:
                        raise ValueError("combat effect follow-up requires evaluation/30 or /49")
                    if request.schema_version == "engine-evaluation/49":
                        from dnd5e_engine.evaluation_haste_delta import canonical_haste_effect
                        from dnd5e_engine.events import EffectExpired

                        snapshot = request.state_snapshot
                        payload = request.payload
                        parent = next(
                            (
                                effect
                                for effect in snapshot.effect_states
                                if (effect.target_id, effect.id, effect.origin)
                                == operation.ended_identity
                            ),
                            None,
                        )
                        if (
                            request.operation_kind != "combat.intent"
                            or not isinstance(snapshot, CombatSnapshot)
                            or not isinstance(payload, CombatIntentPayload)
                            or payload.intent_type != "attack"
                            or parent is None
                            or parent.lifecycle is None
                            or parent
                            != canonical_haste_effect(parent.lifecycle.source_id, parent.target_id)
                            or len(parent.end_effects) != 1
                            or operation.effect != parent.end_effects[0]
                            or not any(
                                isinstance(event, EffectExpired)
                                and event.identity == operation.ended_identity
                                for event in self.proposed_events
                            )
                        ):
                            raise ValueError("Haste follow-up differs from admitted attack graph")
                elif isinstance(operation, SpellMaterialConsume):
                    if (
                        request.schema_version != MATERIAL_SPELL_SCHEMA_VERSION
                        or not isinstance(request.payload, ExplorationSpellCastPayload)
                        or operation.expected.instance_id != request.payload.material_instance_id
                        or operation.expected.owner_id != request.actor_id
                        or operation.expected not in request.state_snapshot.inventory_state.entries
                    ):
                        raise ValueError("material consumption differs from the fixed cast input")
                elif isinstance(operation, InventorySpendCharge):
                    if request.schema_version not in (
                        CHARGED_ITEM_SCHEMA_VERSION,
                        STAFF_CAST_SCHEMA_VERSION,
                    ):
                        raise ValueError("inventory.spend_charge requires evaluation/32 or /41")
                    if (
                        not operation.value.quantity
                        and request.schema_version != STAFF_CAST_SCHEMA_VERSION
                    ):
                        raise ValueError("vanishing items require evaluation/41")
                elif isinstance(operation, CombatEffectCreate):
                    verify_speed_effect_creation(operation, request, self._combat_events())
        if self.rng_transition is not None:
            self.rng_transition.verify_input(request.rng_context)
        if self.stage_facts is not None and self.stage_facts.coverage == "complete":
            from dnd5e_engine.evaluation_stage_validation import verify_stage_result

            verify_stage_result(self.stage_facts, request, self._combat_events(), self.state_delta)

    def _combat_events(self) -> tuple[CombatEvent, ...]:
        """Return only an audited combat event stream for stage and effect verifiers."""
        if any(
            isinstance(event, (ObjectIdentified, MechanismSaveNotApplicable, SaveNotApplicable))
            for event in self.proposed_events
        ):
            raise ValueError("private exploration events are outside combat evidence")
        return cast(tuple[CombatEvent, ...], self.proposed_events)
