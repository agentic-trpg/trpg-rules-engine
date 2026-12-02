"""Combat evaluator event union.

Exhaustively
defined here so per-effect implementers + scenario authors do NOT extend
the union at runtime; any new event type lands as a scaffold-extension
PR that updates this module first.

Typed-semantics rule (CLAUDE.md): every field over a closed set is a
``Literal[...]`` or dedicated enum, never bare ``str``.
"""

from __future__ import annotations

from typing import Annotated, Literal

from dnd5e_srd_data.schema.common import ReactionTriggerKind
from dnd5e_srd_data.schema.environment import EnvironmentalSpec
from pydantic import BaseModel, ConfigDict, Field, model_validator

from dnd5e_engine.effect_identity import EffectIdentity, effect_reference
from dnd5e_engine.evaluation_base import EvaluationModel
from dnd5e_engine.movement import MovementMode
from dnd5e_engine.spell_execution import ExecutionClass, ExecutionFailure
from dnd5e_engine.types.effects import ActiveEffect
from dnd5e_engine.types.objects import CombatObject, ObjectChangeOperation

# ── canonical closed-set aliases ────────────────────────────────────────────

DamageType = Literal[
    "acid",
    "bludgeoning",
    "cold",
    "fire",
    "force",
    "lightning",
    "necrotic",
    "piercing",
    "poison",
    "psychic",
    "radiant",
    "slashing",
    "thunder",
]

Ability = Literal["str", "dex", "con", "int", "wis", "cha"]
RequiredSense = Literal["none", "sight", "hearing"]
CheckContext = Literal[
    "generic", "search", "study", "influence", "hide", "escape", "activity", "internal"
]
CheckCostOwner = Literal["action", "activity", "internal"]

ConditionType = Literal[
    "blinded",
    "charmed",
    "deafened",
    "exhaustion",
    "frightened",
    "grappled",
    "incapacitated",
    "invisible",
    "paralyzed",
    "petrified",
    "poisoned",
    "prone",
    "restrained",
    "stunned",
    "unconscious",
]

AdvantageMode = Literal["advantage", "disadvantage", "normal"]

# F2 — the typed provenance of a single advantage/disadvantage contribution
# feeding ``activities.d20.roll_d20_test``. SRD 5.2 "Advantage and
# Disadvantage" only cares about presence, not count or source, but the
# engine tracks source for narration + future rules interactions (e.g.
# Reliable Talent, Elven Accuracy) that key off *which* source applied.
AdvantageSource = Literal[
    "flag",
    "flag:AttackerAttack",
    "flag:AttackerStrengthAttack",
    "flag:TargetAttackAgainst",
    "flag:AttackerDisadvantage",
    "effect",
    "condition:attacker",
    "condition:target",
    "attacker:Poisoned",
    "attacker:Frightened",
    "attacker:Prone",
    "attacker:Restrained",
    "attacker:Blinded",
    "attacker:Grappled",
    "attacker:Invisible",
    "target:Prone",
    "target:Restrained",
    "target:Blinded",
    "target:Invisible",
    "target:Paralyzed",
    "target:Unconscious",
    "target:Petrified",
    "target:Stunned",
    "target:Grappled",
    "target:Poisoned",
    "trait:MagicResistance",
    "trait:Vex",
    "trait:Sap",
    "trait:PackTactics",
    "trait:SunlightSensitivity",
    "weapon:Heavy",
    "cover",
    "range:long",
    "ranged_in_melee",
    "unseen",
    "dodge",
    "help",
    "trait",
    "armor",
    "charmed",
    "feature_rider",
]

EffectExpiryReason = Literal[
    "save_succeeded",
    "damaged",
    "heavy_armor",
    "duration",
    "concentration_drop",
    "remove_ieffect",
    "combat_end",
    "dispelled",
    "source_dead",
    "moved",
    # SRD 5.2 Bardic Inspiration: "A Bardic Inspiration die is expended when
    # it's rolled." (C20)
    "expended",
    # SRD 5.2 Rage: "The Rage lasts until the end of your next turn" — a Rage
    # its barbarian didn't extend on that turn ends there (C20).
    "not_extended",
    # SRD 5.2 Rage: "it ends early if you ... have the Incapacitated
    # condition" (C20).
    "incapacitated",
    # SRD 5.2 Polymorph: "The spell ends early on the target if it has no
    # Temporary Hit Points left." (C21)
    "temp_hp_depleted",
]

CastFailedReason = Literal[
    "somatic_failure",
    "raging",
    "unsupported_feature",
    "unsupported_reaction",
    "unsupported_area",
    "unsupported_activity",
    "out_of_range",
    "no_slot",
    "target_invalid",
    "concentration_blocked",
    "components_missing",
    "no_action_economy",
    # SRD 5.2 Counterspell — "On a failed save, the spell dissipates with no
    # effect, and the action, Bonus Action, or Reaction used to cast it is
    # wasted." Emitted by the pre-armed reaction queue (orchestrator.py,
    # when a queued Counterspell's Constitution save fails.
    "countered",
    # SRD 5.2 §Limited-Use Features — a capped, rest-recharged
    # feature (Second Wind) invoked again with no uses left and no intervening
    # rest. Mirrors the ``no_action_economy`` reject shape, extended from a
    # per-turn budget to a per-encounter / per-rest one.
    "no_uses_remaining",
    # SRD 5.2 §Charges — a charged item invoked with fewer charges remaining
    # than the activity's cost (``consumption.targets[type=itemUses]``).
    "no_charges_remaining",
    # A variable-charge invocation that violates the activity's
    # ``consumption.scaling`` contract (not allowed, below base cost, or
    # above the evaluated max). Emitted by the use_item charge gate.
    "invalid_charge_spend",
    # SRD 5.2 Charmed — "You can't attack the charmer or target the
    # charmer with damaging abilities or magical effects." (C12)
    "target_is_charmer",
    # C17 R8 — a ritual cast takes 10 extra minutes; the turn economy cannot
    # host it, hosts resolve rituals between combats via
    # ``spellcasting.resolve_ritual_cast``.
    "ritual_in_combat",
    # SRD 5.2 Wild Shape and Polymorph — the named Beast form is missing, not a
    # Beast, or beyond the Druid level's or the target's Challenge Rating
    # limit: "That form can be any Beast you choose that has a Challenge Rating
    # equal to or less than the target's". (C21)
    "invalid_form",
    # SRD 5.2 Wild Shape: "You can't cast spells"; Polymorph: "it can't speak
    # or cast spells" — a shape-shifted caster's cast is refused, and so is a
    # summoned creature's, whose stat block has no Spellcasting. (C21)
    "no_spellcasting",
]

IntentType = Literal[
    "activate_spell",
    "check",
    "attack",
    "cast_spell",
    "use_item",
    "move",
    "dash",
    "dodge",
    "disengage",
    "hide",
    "help",
    "ready",
    "reaction",
    "move_mark",
    "use_feature",
    "pass",
    "drop_concentration",
    # C14 Task 6/7 — Unarmed Strike options (SRD 5.2 §Actions in Combat) and
    # the SRD 5.2 "Ending a Grapple" escape action. All four land together so
    # a later task adding shove/stand_up handlers needs no events.py edit.
    "grapple",
    "shove",
    "stand_up",
    "escape_grapple",
]


# ── round / turn structure ──────────────────────────────────────────────────


class RoundStarted(BaseModel):
    """Describe the beginning of a numbered Combat Round."""

    type: Literal["round_started"] = "round_started"
    round_number: int


class RoundEnded(BaseModel):
    """Mark Combat Round Closure for the given round number."""

    type: Literal["round_ended"] = "round_ended"
    round_number: int


class TurnStarted(BaseModel):
    """Identify the actor at Turn Start."""

    type: Literal["turn_started"] = "turn_started"
    actor_id: str


class TurnEnded(BaseModel):
    """Identify the actor at Turn End."""

    type: Literal["turn_ended"] = "turn_ended"
    actor_id: str


#: The three turn-boundary phases the engine runs hooks at
#: (``dnd5e_engine.turn_lifecycle``). ``round_start`` fires once per round on
#: the initiative wrap; ``turn_start`` / ``turn_end`` bracket each actor's turn.
TurnPhaseName = Literal["round_start", "turn_start", "turn_end"]


class TurnPhase(BaseModel):
    """Marker for a turn-boundary phase — emitted around every turn edge.

    Purely informational: it carries no rules outcome of its own. It marks the
    point in the stream at which the engine ran that phase's lifecycle hooks,
    so a host can render "top of round 3" / "end of Alice's turn" without
    inferring boundaries from ``TurnStarted``/``TurnEnded`` adjacency, and so
    boundary effects (ongoing damage, regeneration, recharge) are attributable
    to a phase rather than to whichever event happened to precede them.

    ``actor_id`` is the actor whose turn is starting or ending, and ``None``
    for ``round_start``. Ordering at a turn boundary is fixed::

        TurnPhase(turn_end, A) -> [turn_end hooks] -> TurnEnded(A)
        -> (on wrap) RoundStarted -> TurnPhase(round_start) -> [round_start hooks]
        -> TurnStarted(B) -> TurnPhase(turn_start, B) -> [turn_start hooks]
    """

    type: Literal["turn_phase"] = "turn_phase"
    actor_id: str | None
    phase: TurnPhaseName
    round_number: int


class IntentSubmitted(BaseModel):
    """Record the mechanical intent entering resolution."""

    type: Literal["intent_submitted"] = "intent_submitted"
    actor_id: str
    intent_type: IntentType
    # Intent-type-specific fields are implementer-extensible; the
    # discriminator + actor_id + intent_type are the stable contract.
    spell_id: str | None = None
    target_id: str | None = None
    item_id: str | None = None
    source_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    activity_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    area_center_cell: str | None = Field(default=None, exclude_if=lambda value: value is None)
    area_target_ids: tuple[str, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


# ── roll resolution ─────────────────────────────────────────────────────────


class AttackRolled(BaseModel):
    """Carry attack roll evidence and the resolved hit qualification."""

    type: Literal["attack_rolled"] = "attack_rolled"
    attacker_id: str
    target_id: str
    roll_total: int
    advantage: AdvantageMode
    is_crit: bool
    is_hit: bool
    # SRD §Opportunity Attacks — *"You can make an opportunity attack when a
    # hostile creature that you can see moves out of your Reach."* The AoO is
    # mechanically identical to a regular Melee Attack roll, so it rides the
    # same event shape. ``True`` marks the attack as triggered by the
    # reactor's Reaction (interrupting the mover's MOVE intent) rather than
    # the attacker's own Action. Consumed by the WS client + future monster-
    # AoO path when the reaction queue lands.
    is_opportunity_attack: bool = False
    # F2 — optional D20 Test provenance (``activities.d20.D20Result``).
    # Additive: unset by pre-F2 callers (e.g. the opportunity-attack path);
    # populated by ``activities/attack.py::resolve_attack`` since F2b.
    # ``natural`` is the KEPT die after advantage — the face actually used
    # for the total once advantage/disadvantage has picked higher/lower, and
    # the die the natural-20 crit / natural-1 fumble test reads. Under
    # advantage/disadvantage it is therefore NOT the first draw; the
    # discarded die is recorded in ``roll_detail`` when the resolver supplies it.
    natural: int | None = None
    # ``modifier`` is the FLAT attack bonus (ability mod + proficiency +
    # parsed ``attack.bonus`` + the weapon's magical bonus). It deliberately
    # EXCLUDES the per-attacker ``passive_attack_bonus`` dice sidecar (SRD
    # §Bless / §Bane, a signed d4 rolled fresh per swing): folding that into
    # the primitive's modifier would change the seeded draw ORDER. So
    # ``roll_total == natural + modifier`` holds only when no Bless/Bane-style
    # sidecar is active on the attacker; with one, the difference is the d4.
    # A separate ``bonus_dice_total`` field is deferred.
    modifier: int | None = None
    # Keep each direction even when the final mode is normal.
    advantage_sources: list[AdvantageSource] = Field(default_factory=list)
    disadvantage_sources: list[AdvantageSource] = Field(default_factory=list)
    # Exact World-owned Faerie Fire instances that supplied the generic effect
    # advantage token. The pair is (source_id, effect_id), in fact-list order.
    visual_effect_instances: tuple[tuple[str, str], ...] = Field(default=())
    # Ordinary resolver attacks retain ordered d20 faces and captured
    # modifier dice with their sources. ``roll_total`` remains authoritative.
    roll_detail: RollDetail | None = None


class AttackMissedPosition(BaseModel):
    """Record a paid empty-cell miss, including rolls from older submissions."""

    type: Literal["attack_missed_position"] = "attack_missed_position"
    attacker_id: str
    target_cell: str
    roll_total: int | None = None
    advantage: AdvantageMode | None = None
    natural: int | None = None
    modifier: int | None = None
    advantage_sources: list[AdvantageSource] = Field(default_factory=list)
    disadvantage_sources: list[AdvantageSource] = Field(default_factory=list)
    roll_detail: RollDetail | None = None

    @model_validator(mode="after")
    def complete_roll_or_empty(self) -> AttackMissedPosition:
        """Keep old complete roll evidence distinct from a genuinely no-die miss."""
        values = (self.roll_total, self.advantage, self.natural, self.modifier)
        if self.roll_detail is None:
            if any(value is not None for value in values) or any(
                (self.advantage_sources, self.disadvantage_sources)
            ):
                raise ValueError("a no-die position miss cannot carry roll evidence")
        elif (
            self.roll_detail.status != "rolled"
            or self.roll_detail.d20 is None
            or any(value is None for value in values)
            or not 0 <= self.roll_detail.d20.kept_index < len(self.roll_detail.d20.faces)
            or self.natural != self.roll_detail.d20.faces[self.roll_detail.d20.kept_index]
        ):
            raise ValueError("a rolled position miss requires complete roll evidence")
        return self


class RiderResourceSpent(BaseModel):
    """Record the resource payment associated with an attack rider."""

    feature_id: str
    cost: int = Field(ge=1)
    maximum: int = Field(ge=0)


class AttackRiderTriggered(BaseModel):
    """Record the rider selected by resolved attack evidence."""

    type: Literal["attack_rider_triggered"] = "attack_rider_triggered"
    attacker_id: str
    target_id: str
    feature_id: str
    activity_id: str
    source_activity_id: str
    trigger: Literal["final_hit", "sneak_attack_damage", "flurry_hit", "reckless_hit"]
    phase: Literal["final_hit_before_damage", "after_damage", "damage_preparation"]
    resource_spent: tuple[RiderResourceSpent, ...] = ()
    sacrificed_sneak_dice: int = Field(default=0, ge=0)
    save_outcome: Literal["success", "failure"] | None = None
    option_ids: tuple[str, ...] = Field(default=(), exclude_if=lambda v: not v)
    damage_activity_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    damage_formula: str | None = Field(default=None, exclude_if=lambda v: v is None)


class EffectModifiersConsumed(BaseModel):
    """Consume specific one-roll grants while retaining the effect's other clauses."""

    type: Literal["effect_modifiers_consumed"] = "effect_modifiers_consumed"
    target_id: str
    effect_id: str
    origin: str
    effect_instance_id: str | None = Field(
        default=None, min_length=1, exclude_if=lambda v: v is None
    )
    keys: tuple[
        Literal["flags.attack.next_advantage", "attack.next_bonus", "flags.save.next_disadvantage"],
        ...,
    ]

    @property
    def identity(self) -> EffectIdentity:
        """Identify the effect whose one-use clauses were spent."""
        return effect_reference(
            self.target_id, self.effect_id, self.origin, self.effect_instance_id
        )


class RollD20Detail(BaseModel):
    """Record d20 faces in order and identify a supplied test value when forced."""

    faces: list[int]
    kept_index: int
    origin: Literal["rng", "forced"] = "rng"


class RollFixedModifier(BaseModel):
    """Record one signed fixed contribution from an admitted mechanical input."""

    kind: Literal["fixed"] = "fixed"
    source: str
    value: int


class EffectRollSource(BaseModel):
    """Identify the exact application and bound rule entry which added a die."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    effect_instance_id: str = Field(min_length=1)
    rule_entry_id: str = Field(min_length=1)


class RollDieModifier(BaseModel):
    """Record a bonus die's positive face and signed contribution separately."""

    kind: Literal["die"] = "die"
    source: str
    sides: int
    face: int
    value: int
    effect_source: EffectRollSource | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class RollDetail(BaseModel):
    """Describe captured d20 faces and resolved modifier contributions.

    Attack, check and save paths include contributions they capture while
    resolving the roll. Automatic outcomes have no d20 or modifiers.
    """

    status: Literal["rolled", "automatic_failure", "automatic_success"]
    d20: RollD20Detail | None
    modifiers: list[RollFixedModifier | RollDieModifier] = Field(default_factory=list)


class SaveRolled(BaseModel):
    """Carry the saving throw outcome and optional Roll Evidence.

    A Repeated Saving Throw can also identify its application by Effect Instance ID.
    """

    type: Literal["save_rolled"] = "save_rolled"
    target_id: str
    ability: Ability
    dc: int
    roll_total: int
    succeeded: bool
    # F2 — the resolved D20 Test mode, matching ``AttackRolled.advantage``.
    # Defaults to ``"normal"`` so pre-F2 constructors stay valid.
    advantage: AdvantageMode = "normal"
    # F2 — optional D20 Test provenance; see ``AttackRolled``.
    natural: int | None = None
    modifier: int | None = None
    advantage_sources: list[AdvantageSource] = Field(default_factory=list)
    disadvantage_sources: list[AdvantageSource] = Field(default_factory=list)
    roll_detail: RollDetail | None = Field(default=None, exclude_if=lambda v: v is None)
    effect_instance_id: str | None = Field(
        default=None, min_length=1, exclude_if=lambda v: v is None
    )


class CheckRolled(BaseModel):
    """Carry ability check evidence and its outcome."""

    type: Literal["check_rolled"] = "check_rolled"
    actor_id: str
    ability: Ability
    skill: str | None
    dc: int | None
    roll_total: int
    succeeded: bool | None
    # F2 — the resolved D20 Test mode, matching ``AttackRolled.advantage``.
    # Defaults to ``"normal"`` so pre-F2 constructors stay valid.
    advantage: AdvantageMode = "normal"
    # F2 — optional D20 Test provenance; see ``AttackRolled``.
    natural: int | None = None
    modifier: int | None = None
    roll_detail: RollDetail | None = Field(default=None, exclude_if=lambda v: v is None)
    target_id: str | None = None
    context: CheckContext = "activity"
    required_sense: RequiredSense = "none"
    social_interaction: bool = False
    cost_owner: CheckCostOwner = "activity"
    activity_id: str | None = None
    auto_failure: Literal["sight", "hearing"] | None = None
    rolled_natural: int | None = None
    reliable_talent_applied: bool = False
    inspiration_bonus: int = 0
    advantage_sources: list[AdvantageSource] = Field(default_factory=list)
    disadvantage_sources: list[AdvantageSource] = Field(default_factory=list)


# ── damage / healing / temp HP ──────────────────────────────────────────────


class DamageApplied(BaseModel):
    """Describe resolved damage and its source/instance attribution."""

    type: Literal["damage_applied"] = "damage_applied"
    target_id: str
    amount: int
    damage_type: DamageType
    is_overkill: bool
    # C15 — damage-source attribution: weapon slug / synthesized activity id /
    # ``"mastery:<slug>"`` for procs, or ``spell:<slug>:<activity_id>``.
    # ``None`` remains valid for external or environmental producers.
    source_id: str | None = None
    # Parent invocation, such as the item activity that delegated this spell.
    source_parent_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # The creature that caused the damage; None for environmental/unknown
    # sources. Independent of whose turn the event happens on.
    source_actor_id: str | None = None
    # All damage types from one hit/save against one target share this
    # deterministic identity. None keeps legacy external producers valid.
    damage_instance_id: str | None = None
    # C15 — whether this damage event was a critical hit; feeds the
    # crit-at-0-HP two-death-save-failures clause (SRD §Damage at 0 HP).
    is_crit: bool = False


class HealingDieDraw(BaseModel):
    """Record one raw healing die face drawn during expression evaluation."""

    die_size: int = Field(ge=1)
    face: int = Field(ge=1)


class HealingRollDetail(BaseModel):
    """Keep raw dice and reviewed additive bonuses separate from applied HP."""

    dice: tuple[HealingDieDraw, ...]
    fixed_addends: tuple[RollFixedModifier, ...]


class HealingApplied(BaseModel):
    """Describe a healing amount; its cap semantics belong to the producing path."""

    type: Literal["healing_applied"] = "healing_applied"
    target_id: str
    amount: int
    roll_detail: HealingRollDetail | None = Field(default=None, exclude_if=lambda v: v is None)


class TempHpApplied(BaseModel):
    """Describe a resolved temporary-HP grant."""

    type: Literal["temphp_applied"] = "temphp_applied"
    target_id: str
    amount: int


class RechargeRolled(BaseModel):
    """SRD 5.2 "Recharge X–Y": the 1d6 rolled at the start of the monster's
    turn for a spent part. ``threshold`` is the stat block's notation
    (``"5-6"``, ``"6"``); ``succeeded`` means the part is usable again."""

    type: Literal["recharge_rolled"] = "recharge_rolled"
    monster_id: str
    action_slug: str
    roll: int
    threshold: str
    succeeded: bool


# ── effects + conditions ────────────────────────────────────────────────────


class EffectApplied(BaseModel):
    """Identify an active effect added by resolution."""

    type: Literal["effect_applied"] = "effect_applied"
    effect: ActiveEffect
    # statuses live on `effect.statuses`; no separate field — there is
    # no bridge step in .


class EffectExpired(BaseModel):
    """Identify an effect removed at a lifecycle boundary."""

    type: Literal["effect_expired"] = "effect_expired"
    effect_id: str
    target_id: str
    origin: str
    reason: EffectExpiryReason
    effect_instance_id: str | None = Field(
        default=None, min_length=1, exclude_if=lambda v: v is None
    )

    @property
    def identity(self) -> EffectIdentity:
        """Identify the one ended instance and its captured rule facts."""
        return effect_reference(
            self.target_id, self.effect_id, self.origin, self.effect_instance_id
        )


class ConditionApplied(BaseModel):
    """Identify a condition applied to a target."""

    type: Literal["condition_applied"] = "condition_applied"
    target_id: str
    condition: ConditionType


class ConditionRemoved(BaseModel):
    """Identify a condition removed from a target."""

    type: Literal["condition_removed"] = "condition_removed"
    target_id: str
    condition: ConditionType
    # Explicit cures end this condition from every source. Expiring one effect
    # keeps the default False so another effect can still maintain the condition.
    all_sources: bool = False


# ── concentration ───────────────────────────────────────────────────────────


class ConcentrationCheck(BaseModel):
    """Record a Concentration Saving Throw after positive damage.

    The Constitution saving throw DC is the higher of 10 and half the
    post-defense damage, rounded down and capped at 30. The shared rule
    produces this event as the roll's evidence. Consumers counting saving
    throws should include this event as well as ``SaveRolled``.
    """

    type: Literal["concentration_check"] = "concentration_check"
    target_id: str
    dc: int
    roll_total: int
    succeeded: bool
    # F2 — the resolved D20 Test mode, matching ``AttackRolled.advantage``.
    advantage: AdvantageMode = "normal"
    # F2 — optional D20 Test provenance; see ``AttackRolled``.
    natural: int | None = None
    modifier: int | None = None
    advantage_sources: list[AdvantageSource] = Field(default_factory=list)
    disadvantage_sources: list[AdvantageSource] = Field(default_factory=list)


class ConcentrationDropped(BaseModel):
    """Identify a concentration source whose chain ended."""

    type: Literal["concentration_dropped"] = "concentration_dropped"
    target_id: str
    effect_name: str


# ── death + stabilization ───────────────────────────────────────────────────


class Unconscious(BaseModel):
    """Describe a target becoming unconscious."""

    type: Literal["unconscious"] = "unconscious"
    target_id: str


class DeathSaveStarted(BaseModel):
    """Describe entry into the death-save lifecycle."""

    type: Literal["death_save_started"] = "death_save_started"
    target_id: str


class DeathSaveRolled(BaseModel):
    """Carry the actual death-save d20, outcome, and post-roll counters.

    Optional dice evidence permits reading persisted events from older builds.
    """

    type: Literal["death_save_rolled"] = "death_save_rolled"
    target_id: str
    roll_total: int
    outcome: Literal["success", "failure", "crit_success", "crit_failure"]
    running_successes: int
    running_failures: int
    advantage: AdvantageMode | None = Field(default=None, exclude_if=lambda v: v is None)
    natural: int | None = Field(default=None, exclude_if=lambda v: v is None)
    modifier: int | None = Field(default=None, exclude_if=lambda v: v is None)
    dice_expression: Literal["1d20", "2d20kh1", "2d20kl1"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    advantage_sources: list[AdvantageSource] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    disadvantage_sources: list[AdvantageSource] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    roll_detail: RollDetail | None = Field(default=None, exclude_if=lambda v: v is None)


class Stabilized(BaseModel):
    """Describe a dying target becoming stable."""

    type: Literal["stabilized"] = "stabilized"
    target_id: str


class Death(BaseModel):
    """Describe a resolved target death and its mechanical reason."""

    type: Literal["death"] = "death"
    target_id: str
    reason: Literal["damage", "death_saves", "instant_kill"]


# ── movement / zones ────────────────────────────────────────────────────────


class ZoneTransit(BaseModel):
    """Never emitted. Kept in the ``CombatEvent`` union so a host that still
    imports it keeps working; a later breaking release removes it."""

    type: Literal["zone_transit"] = "zone_transit"
    actor_id: str
    from_zone: str
    to_zone: str
    feet_spent: int


class ActorMoved(BaseModel):
    """Emitted when a walk moves an actor: a MOVE intent, or the monster AI's
    closing walk or flee. A MOVE intent emits one event per uninterrupted run
    of steps (``distance_ft`` = the run's feet): one for the whole move unless
    a step provokes an opportunity attack, which then lands between the run
    before it and the rest (SRD 5.2: "The attack occurs right before the
    creature leaves your reach"). The monster AI's walks emit one per step.

    Movement does NOT end the turn — the actor may still take Action / Bonus
    Action / etc.
    """

    type: Literal["actor_moved"] = "actor_moved"
    actor_id: str
    from_zone: str
    to_zone: str
    distance_ft: int
    forced: bool = False
    movement_mode: MovementMode = "walk"
    movement_cost_ft: int = 0
    path: tuple[str, ...] = ()


class CombatantMoved(BaseModel):
    """Emitted when the ENGINE relocates a combatant outside a MOVE intent —
    forced movement (Thunderwave's "pushed 10 feet away from you", the Push
    weapon mastery, Shove). ``forced=True`` for every emitter today; the flag
    exists so a future non-forced engine relocation (teleport riders) can reuse
    the event without a new type. Intent-driven moves stay ``ActorMoved``.
    Forced movement consumes no movement budget and provokes no opportunity
    attack (SRD 5.2 §Opportunity Attacks: "You also don't provoke an
    Opportunity Attack when … something moves you without using your movement").
    """

    type: Literal["combatant_moved"] = "combatant_moved"
    actor_id: str
    from_zone: str
    to_zone: str
    distance_ft: int
    forced: bool
    movement_mode: MovementMode = "walk"
    movement_cost_ft: int = 0
    dragged_by: str | None = None


class DashTaken(BaseModel):
    """Emitted when a Dash intent succeeds.

    SRD §Combat — Dash: the actor's movement budget is doubled for the
    current turn (``movement_remaining += base_speed``). ``budget_consumed``
    captures whether the Dash was taken as the Action (default) or as a
    Cunning Action Bonus Action — granted at Rogue 2 and found via the
    actor's per-class granted features, not its primary class slug. Dash does
    NOT advance the turn — the actor keeps initiative and may follow with
    MOVE / other intents.
    """

    type: Literal["dash_taken"] = "dash_taken"
    actor_id: str
    doubled_movement_remaining: int
    budget_consumed: Literal["action", "bonus_action"]


class MoveFailed(BaseModel):
    """Emitted when a MOVE intent is rejected post-validation.

    Mirrors ``CastFailed`` for movement: the actor keeps the turn, no
    budget is consumed, and the failure surfaces a typed reason the WS
    client can branch on.
    """

    type: Literal["move_failed"] = "move_failed"
    actor_id: str
    reason: Literal[
        "not_adjacent",
        "insufficient_movement",
        "combat_ended",
        "not_actor_turn",
        # C16 — multi-cell moves (SRD 5.2 §Movement and Position, "Playing on a Grid").
        "unreachable",  # no legal route (walls / blocked cells / enemies box the mover in)
        "occupied",  # "You can't willingly end a move in a space occupied by another creature."
        "blocked_path",  # the single requested step crosses a wall or cuts a blocked corner
        # SRD 5.2 "Speed 0" conditions (Grappled / Restrained / Paralyzed /
        # Petrified / Unconscious) or Exhaustion reducing Speed to 0 (C12).
        "speed_zero",
        # SRD 5.2 Frightened: "You can't willingly move closer to the
        # source of fear." (C16b)
        "frightened",
        "prone",
    ]


class AttackFailed(BaseModel):
    """Emitted when an ATTACK intent is rejected pre-evaluation.

    Mirrors ``CastFailed`` for weapon attacks: the actor keeps the turn,
    no action budget is consumed, and the failure surfaces a typed
    reason. ``out_of_range`` fires when the target is beyond the weapon's
    reach (melee) or long range (ranged), out of line of sight, or behind
    total cover; ``target_invalid`` covers missing-target / non-combatant
    target cases; ``no_action_economy`` mirrors the spell path's gate
    for parity.
    """

    type: Literal["attack_failed"] = "attack_failed"
    actor_id: str
    target_id: str | None
    reason: Literal[
        "out_of_range",
        "target_invalid",
        "no_action_economy",
        # SRD 5.2 Charmed — "You can't attack the charmer or target the
        # charmer with damaging abilities or magical effects." (C12)
        "target_is_charmer",
        # SRD 5.2 Loading — "You can fire only one piece of ammunition from
        # a Loading weapon when you use an action, a Bonus Action, or a
        # Reaction to fire it, regardless of the number of attacks you can
        # normally make." The cap resets for each new Attack action;
        # Bonus Actions and Reactions are separate payments.
        "weapon_already_fired",
        # SRD 5.2 Bardic Inspiration — the attack asked to redeem a die
        # (``PlayerIntent.redeem_granted_die``) its attacker does not hold, or
        # whose bard is not in this combat. (C20)
        "no_granted_die",
        # The attack names something its attacker can't attack with now (C21):
        # an action its current stat block lacks or that makes no attack roll;
        # a weapon while shape-shifted (SRD 5.2 Polymorph: "The target's gear
        # melds into the new form"); for a summoned creature, anything but one
        # of its stat block's attacks (a weapon, an Unarmed Strike, a Grapple
        # or a Shove included); or a Spiritual Weapon force it doesn't own, or
        # on the turn the spell made its attack ("As a Bonus Action on your
        # later turns, you can move the force up to 20 feet and repeat the
        # attack").
        "action_unavailable",
        "unsupported_rider",
    ]


# ── areas of effect ─────────────────────────────────────────────────────────

#: SRD 5.2's six area shapes (§Areas of Effect).
AreaShape = Literal["cone", "cube", "cylinder", "emanation", "line", "sphere"]


class CombatObjectChanged(BaseModel):
    """Describe a trusted combat object mutation."""

    type: Literal["combat_object_changed"] = "combat_object_changed"
    object_id: str
    source_id: str
    operation: ObjectChangeOperation
    before: CombatObject | None
    after: CombatObject | None


class AreaCreated(BaseModel):
    """A persistent area now exists; hosts need not infer it from narration."""

    type: Literal["area_created"] = "area_created"
    area_id: str
    actor_id: str
    source_id: str
    source_kind: Literal["spell", "item"]
    activity_id: str
    placement: Literal["stationary", "follow-source", "follow-object"]
    origin_object_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    includes_origin_object: bool | None = Field(default=None, exclude_if=lambda v: v is None)
    shape: AreaShape
    grid_shape: Literal["sphere", "cone", "line", "cube", "cylinder", "square"]
    size_ft: int
    origin: str
    excluded_ids: tuple[str, ...]
    duration_rounds: int | None
    concentration: bool
    slot_level: int | None
    save_dc: int | None
    triggers: tuple[
        Literal[
            "appearance", "enter", "area-enters-creature", "turn-start-inside", "turn-end-inside"
        ],
        ...,
    ]
    height_ft: int | None = Field(default=None, exclude_if=lambda v: v is None)
    environment: EnvironmentalSpec | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class AreaRelocated(BaseModel):
    """One committed destination; transit cells never imply area arrivals."""

    type: Literal["area_relocated"] = "area_relocated"
    area_id: str
    actor_id: str
    source_id: str
    from_origin: str
    origin: str


class AreaExpired(BaseModel):
    """Identify a persistent area whose lifecycle ended."""

    type: Literal["area_expired"] = "area_expired"
    area_id: str
    actor_id: str
    source_id: str
    reason: Literal[
        "duration", "concentration_drop", "source_removed", "dispelled", "strong_wind", "combat_end"
    ]
    cause_id: str | None = None


class AreaTargeted(BaseModel):
    """An area of effect was placed, before anything in it rolls.

    ``origin`` is the point of origin's cell and ``direction`` the aim of a
    Cone, Cube or Line (``None`` for the other shapes). ``affected_ids`` are
    the creatures the area affects; ``excluded_ids`` are the creatures standing
    in it that it spares — by its creator's choice (SRD 5.2 "each creature of
    your choice"), by the side it names ("each enemy"), or beyond the number it
    affects ("up to six creatures"). Both lists follow initiative order; a
    creature outside the area appears in neither.
    """

    type: Literal["area_targeted"] = "area_targeted"
    actor_id: str
    source_id: str
    shape: AreaShape
    size_ft: int
    origin: str
    direction: tuple[int, int] | None
    affected_ids: list[str]
    excluded_ids: list[str]
    source_spell_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    source_activity_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    source_parent_id: str | None = Field(default=None, exclude_if=lambda v: v is None)


# ── spell / reaction outcomes ───────────────────────────────────────────────


class CastFailed(BaseModel):
    """Describe spell resolution failure and its structured reason."""

    type: Literal["cast_failed"] = "cast_failed"
    actor_id: str
    spell_id: str
    reason: CastFailedReason
    execution_failure: ExecutionFailure | None = Field(default=None, exclude_if=lambda v: v is None)


class SomaticSpellRolled(BaseModel):
    """Carry the roll evidence for a somatic failure check."""

    type: Literal["somatic_spell_rolled"] = "somatic_spell_rolled"
    actor_id: str
    spell_id: str
    roll: int = Field(ge=1, le=100)
    failure_percent: int = Field(ge=1, le=100)
    failed: bool


class ItemDepletionRolled(BaseModel):
    """Record the last-charge roll for one exact magic item."""

    type: Literal["item_depletion_rolled"] = "item_depletion_rolled"
    actor_id: str
    instance_id: str
    roll: int = Field(ge=1, le=20)


class SpellCast(BaseModel):
    """SRD 5.2 §Components: "A spell's components are physical requirements
    the spellcaster must meet to cast the spell." Metadata only — never
    enforced (host decision, spec §5 C17). Emitted at every cast site (on-turn,
    readied-reaction resolve, Counterspell drain) so a host can render
    component/material bookkeeping without re-deriving it from the spell doc.
    """

    type: Literal["spell_cast"] = "spell_cast"
    actor_id: str
    spell_id: str
    slot_level: int | None  # None for a cantrip
    # ritual: the spell CARRIES the Ritual tag (never True for an in-combat
    # ritual cast — that path is rejected before this event is ever emitted).
    ritual: bool
    components: list[Literal["V", "S", "M"]]  # sorted V, S, M
    material: str | None  # Spell.materials.value or None when empty
    material_consumed: bool
    material_cost_gp: int
    execution_class: ExecutionClass | None = Field(default=None, exclude_if=lambda v: v is None)
    item_cast_level: int | None = Field(default=None, ge=1, le=9, exclude_if=lambda v: v is None)


class ObjectIdentification(EvaluationModel):
    """Describe the selected object's known properties and instance-level facts."""

    target_id: Annotated[str, Field(min_length=1, max_length=256)]
    item_slug: Annotated[str, Field(min_length=1, max_length=256)]
    item_name: str
    properties_and_use: str
    requires_attunement: bool
    charges_remaining: Annotated[int, Field(ge=0)]
    ongoing_spells: tuple[str, ...]
    created_by_spell: None = None


class ObjectIdentified(EvaluationModel):
    """Carry the caster's private rules result to the Activity owner."""

    type: Literal["object_identified"] = "object_identified"
    actor_id: Annotated[str, Field(min_length=1, max_length=256)]
    identification: ObjectIdentification


class ProvisionalAttackEvidence(BaseModel):
    """The already-rolled hit before its authorized reaction; never a second roll."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    attacker_id: str
    target_id: str
    source_activity_id: str
    natural: Annotated[int, Field(ge=1, le=20)]
    roll_total: int
    effective_ac: int
    is_crit: bool
    is_opportunity_attack: bool
    provisional_hit: Literal[True]


class ReactionTriggered(BaseModel):
    """Identify a reaction selected by its triggering event."""

    type: Literal["reaction_triggered"] = "reaction_triggered"
    actor_id: str
    reaction_name: str
    trigger_event_uuid: str | None = None
    trigger_kind: ReactionTriggerKind | None = None
    triggering_actor_id: str | None = None
    affected_target_id: str | None = None
    source_spell_id: str | None = None
    source_activity_id: str | None = None
    damage_instance_id: str | None = None
    provisional_attack: ProvisionalAttackEvidence | None = Field(
        default=None, exclude_if=lambda v: v is None
    )


# ── roster ──────────────────────────────────────────────────────────────────

#: Why a summoned creature left the initiative order (C21). SRD 5.2 Summon
#: Dragon: "The creature disappears when it drops to 0 Hit Points or when the
#: spell ends."
CombatantLeftReason = Literal["concentration_drop", "spell_ended", "zero_hp"]


class CombatantJoined(BaseModel):
    """A summoned creature joined the initiative order mid-combat (C21).

    SRD 5.2 Summon Dragon: "In combat, the creature shares your Initiative
    count, but it takes its turn immediately after yours." The event carries
    everything a host needs to seat the creature itself; it is emitted once
    the creature is in the order, so a live view read on it already lists it.
    """

    type: Literal["combatant_joined"] = "combatant_joined"
    entity_id: str  # "summon:<owner>:<stat block>:<n>"
    name: str  # the stat block's name ("Draconic Spirit")
    stat_block_slug: str
    origin_caster_id: str
    spell_id: str
    initiative_count: int  # the caster's count: "shares your Initiative count"
    after_entity_id: str  # acts right after it: its caster, or that caster's previous summon
    zone_id: str
    hp_max: int
    ac: int


class CombatantLeft(BaseModel):
    """A summoned creature left the initiative order (C21).

    SRD 5.2 Summon Dragon: "The creature disappears when it drops to 0 Hit
    Points or when the spell ends." ``concentration_drop`` when its caster's
    concentration on the spell ends for any reason but the spell's maximum
    duration, ``spell_ended`` at that duration, ``zero_hp`` at 0 Hit Points.
    Emitted once the creature is out of the order: a live view read on it no
    longer lists it. When it was the current actor, the turn passes on once
    the intent or legendary action that removed it has resolved: after the
    rest of that resolution's events, a creature that left during its own
    intent gets its ``TurnPhase(turn_end)`` and ``TurnEnded`` as any turn
    ends, then the next creature's ``TurnStarted`` follows.
    """

    type: Literal["combatant_left"] = "combatant_left"
    entity_id: str
    reason: CombatantLeftReason


# ── combat lifecycle ────────────────────────────────────────────────────────


class CombatEnded(BaseModel):
    """Describe the resolved combat termination and outcome."""

    type: Literal["combat_ended"] = "combat_ended"
    reason: Literal["victory", "defeat_tpk", "flee", "forced"]
    condition_id: Annotated[str, Field(min_length=1, max_length=256)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class LegendaryActionUsed(BaseModel):
    """A monster spent one of its legendary-action uses (SRD 5.2: "it
    regains all expended uses at the start of each of its turns"). Emitted
    before the chosen action's own events (attack/save/cast) so a host can
    narrate "the dragon takes a legendary action" ahead of its resolution.
    """

    type: Literal["legendary_action_used"] = "legendary_action_used"
    actor_id: str
    action_slug: str
    uses_remaining: int


class LegendaryResistanceUsed(BaseModel):
    """A monster spent one of its per-day Legendary Resistance uses to
    convert a saving throw it had just failed into a success. Emitted AFTER
    the roll it converts — a ``SaveRolled``, or a concentration check's
    ``ConcentrationCheck`` — which already carries ``succeeded=True``, so a
    host sees the roll before the narration of the resistance spend. The
    per-day pool is NOT reset at turn start.
    """

    type: Literal["legendary_resistance_used"] = "legendary_resistance_used"
    actor_id: str
    uses_remaining: int


class RestSpend(BaseModel):
    """Record spent Hit Dice, adjusted healing, and optional original draw evidence."""

    model_config = {"extra": "forbid", "frozen": True}
    pool_id: str = Field(min_length=1)
    die_size: Literal[6, 8, 10, 12]
    amount: int = Field(ge=1)
    healing_rolls: tuple[int, ...]
    raw_faces: tuple[int, ...] | None = Field(default=None, exclude_if=lambda v: v is None)
    constitution_modifier: int | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def roll_count(self) -> RestSpend:
        """Validate that supplied roll evidence contains the required number of dice."""
        if len(self.healing_rolls) != self.amount or any(n < 1 for n in self.healing_rolls):
            raise ValueError("rest roll evidence must match spent dice")
        faces, modifier = self.raw_faces, self.constitution_modifier
        if faces is None and modifier is None:
            return self
        if faces is None or modifier is None:
            raise ValueError("rest raw faces and Constitution modifier must appear together")
        if len(faces) != self.amount or any(not 1 <= face <= self.die_size for face in faces):
            raise ValueError("rest raw faces must match spent dice and die size")
        if self.healing_rolls != tuple(max(1, face + modifier) for face in faces):
            raise ValueError("rest adjusted healing differs from raw faces and Constitution")
        return self


class RestResolved(BaseModel):
    """Describe completed rest recovery for an actor."""

    model_config = {"extra": "forbid", "frozen": True}
    type: Literal["rest_resolved"] = "rest_resolved"
    actor_id: str
    rest_type: Literal["short", "long"]
    hit_dice: tuple[RestSpend, ...]
    hit_dice_restored: dict[Annotated[str, Field(min_length=1)], Annotated[int, Field(ge=0)]]
    spell_slots_restored: dict[Annotated[int, Field(ge=1, le=9)], Annotated[int, Field(ge=0)]]
    pact_slots_restored: dict[Annotated[int, Field(ge=1, le=9)], Annotated[int, Field(ge=0)]]
    feature_uses_restored: dict[Annotated[str, Field(min_length=1)], Annotated[int, Field(ge=0)]]
    hp_regained: int = Field(ge=0)


CombatEvent = Annotated[
    RoundStarted
    | RoundEnded
    | TurnStarted
    | TurnEnded
    | TurnPhase
    | IntentSubmitted
    | AttackRolled
    | AttackMissedPosition
    | AttackRiderTriggered
    | EffectModifiersConsumed
    | SaveRolled
    | RestResolved
    | CheckRolled
    | DamageApplied
    | HealingApplied
    | TempHpApplied
    | EffectApplied
    | EffectExpired
    | ConditionApplied
    | ConditionRemoved
    | ConcentrationCheck
    | ConcentrationDropped
    | Unconscious
    | DeathSaveStarted
    | DeathSaveRolled
    | Stabilized
    | Death
    | ZoneTransit
    | ActorMoved
    | CombatantMoved
    | CombatantJoined
    | CombatantLeft
    | DashTaken
    | MoveFailed
    | AttackFailed
    | AreaTargeted
    | AreaCreated
    | CombatObjectChanged
    | AreaRelocated
    | AreaExpired
    | CastFailed
    | SomaticSpellRolled
    | SpellCast
    | ItemDepletionRolled
    | ReactionTriggered
    | CombatEnded
    | RechargeRolled
    | LegendaryActionUsed
    | LegendaryResistanceUsed,
    Field(discriminator="type"),
]


# Exhaustive registry — used by the smoke test to assert no orphan
# subclasses; per-effect implementers consult it to confirm an event
# they want to emit is reachable from the union.
ALL_COMBAT_EVENT_TYPES: tuple[type[BaseModel], ...] = (
    RoundStarted,
    RoundEnded,
    TurnStarted,
    TurnEnded,
    TurnPhase,
    IntentSubmitted,
    AttackRolled,
    AttackMissedPosition,
    AttackRiderTriggered,
    EffectModifiersConsumed,
    SaveRolled,
    RestResolved,
    CheckRolled,
    DamageApplied,
    HealingApplied,
    TempHpApplied,
    EffectApplied,
    EffectExpired,
    ConditionApplied,
    ConditionRemoved,
    ConcentrationCheck,
    ConcentrationDropped,
    Unconscious,
    DeathSaveStarted,
    DeathSaveRolled,
    Stabilized,
    Death,
    ZoneTransit,
    ActorMoved,
    CombatantMoved,
    CombatantJoined,
    CombatantLeft,
    DashTaken,
    MoveFailed,
    AttackFailed,
    AreaTargeted,
    AreaCreated,
    CombatObjectChanged,
    AreaRelocated,
    AreaExpired,
    CastFailed,
    SomaticSpellRolled,
    SpellCast,
    ItemDepletionRolled,
    ReactionTriggered,
    CombatEnded,
    RechargeRolled,
    LegendaryActionUsed,
    LegendaryResistanceUsed,
)


__all__ = [
    "ALL_COMBAT_EVENT_TYPES",
    "Ability",
    "ActorMoved",
    "AdvantageMode",
    "AdvantageSource",
    "AreaCreated",
    "AreaExpired",
    "AreaRelocated",
    "AreaShape",
    "AreaTargeted",
    "AttackFailed",
    "AttackMissedPosition",
    "AttackRiderTriggered",
    "AttackRolled",
    "CastFailed",
    "CastFailedReason",
    "CheckContext",
    "CheckCostOwner",
    "CheckRolled",
    "CombatEnded",
    "CombatEvent",
    "CombatObjectChanged",
    "CombatantJoined",
    "CombatantLeft",
    "CombatantLeftReason",
    "CombatantMoved",
    "ConcentrationCheck",
    "ConcentrationDropped",
    "ConditionApplied",
    "ConditionRemoved",
    "ConditionType",
    "DamageApplied",
    "DamageType",
    "DashTaken",
    "Death",
    "DeathSaveRolled",
    "DeathSaveStarted",
    "EffectApplied",
    "EffectExpired",
    "EffectExpiryReason",
    "EffectModifiersConsumed",
    "HealingApplied",
    "IntentSubmitted",
    "IntentType",
    "ItemDepletionRolled",
    "LegendaryActionUsed",
    "LegendaryResistanceUsed",
    "MoveFailed",
    "ReactionTriggered",
    "RechargeRolled",
    "RequiredSense",
    "RestResolved",
    "RestSpend",
    "RiderResourceSpent",
    "RoundEnded",
    "RoundStarted",
    "SaveRolled",
    "SomaticSpellRolled",
    "SpellCast",
    "Stabilized",
    "TempHpApplied",
    "TurnEnded",
    "TurnPhase",
    "TurnPhaseName",
    "TurnStarted",
    "Unconscious",
    "ZoneTransit",
]
