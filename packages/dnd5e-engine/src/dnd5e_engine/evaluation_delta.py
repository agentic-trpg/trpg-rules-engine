"""Closed typed proposals for the supported stateless operations."""

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from dnd5e_engine.evaluation_aid import PairedHPTransition
from dnd5e_engine.evaluation_base import EvaluationModel
from dnd5e_engine.evaluation_cast_activity import WorldCastActivityBegin
from dnd5e_engine.evaluation_duration_clock import CombatDurationClock
from dnd5e_engine.evaluation_effects import EffectState
from dnd5e_engine.evaluation_environmental_contracts import (
    WorldEnvironmentalEffectCreate as WorldEnvironmentalEffectCreate,
)
from dnd5e_engine.evaluation_environmental_contracts import (
    WorldEnvironmentalEffectEnd as WorldEnvironmentalEffectEnd,
)
from dnd5e_engine.evaluation_environmental_contracts import WorldVisualEffectCreate
from dnd5e_engine.evaluation_haste_delta import (
    EffectFollowUpCreate,
    HasteGraphCreate,
    application_clock,
)
from dnd5e_engine.evaluation_hold_delta import HoldPersonGraphCreate
from dnd5e_engine.evaluation_reaction_state import PredeclaredReactionState
from dnd5e_engine.evaluation_resources import ResourcePool
from dnd5e_engine.evaluation_ruleset import get_default_ruleset
from dnd5e_engine.evaluation_shield_delta import ShieldStateTransition
from dnd5e_engine.evaluation_spell_materials import SpellMaterialConsume as SpellMaterialConsume
from dnd5e_engine.evaluation_spell_termination import WorldSpellEnd
from dnd5e_engine.evaluation_state import (
    ClosureDeath,
    CombatSetupState,
    CombatState,
    ConditionLink,
    ConditionRecord,
    DeathSaveRecord,
    InventoryEntry,
    LifecycleRecord,
    MovementLedgerState,
)
from dnd5e_engine.evaluation_world_effect import WorldEffectApplication
from dnd5e_engine.outcome import DeathRecord


class AttackBudgetState(EvaluationModel):
    """Represent guarded action and attack counters for a budget transition."""

    action_available: bool
    bonus_action_available: bool
    reaction_available: bool
    action_taken_this_turn: bool
    bonus_action_taken_this_turn: bool
    attack_action_attacks_made: int
    attack_rolls_made_this_turn: int
    action_grants_spent: tuple[tuple[str, str], ...]
    action_grant_groups_spent: tuple[str, ...]
    movement_remaining: int
    disengaging_this_turn: bool
    sneak_attack_spent_this_turn: bool
    attacks_remaining: int
    attack_action_engaged: bool
    light_weapon_swing_slug: str | None
    restricted_light_weapon_swing_slug: str | None
    offhand_attack_spent: bool
    dodging: bool
    loading_weapon_fired_this_action: bool
    cleave_spent_this_turn: bool
    flurry_strikes_remaining: int
    extra_actions_remaining: int
    action_surge_used_this_turn: bool

    @model_validator(mode="after")
    def bounds(self) -> Self:
        """Reject negative counters or values outside the component's mechanical bounds."""
        counts = (
            self.attack_action_attacks_made,
            self.attack_rolls_made_this_turn,
            self.movement_remaining,
            self.attacks_remaining,
            self.flurry_strikes_remaining,
            self.extra_actions_remaining,
        )
        if any(value < 0 for value in counts):
            raise ValueError("negative action budget")
        return self


class DeathState(EvaluationModel):
    """Represent actor death-save and life-state facts in a guarded change."""

    is_alive: bool
    death_saves: DeathSaveRecord | None


class TurnState(EvaluationModel):
    """Represent the combat turn/round facts guarded by a turn update."""

    current_turn_index: Annotated[int, Field(ge=0)]
    round_number: Annotated[int, Field(ge=1)]
    turn_serial: Annotated[int, Field(ge=0)]
    monster_turn_start_done: tuple[int, str] | None
    last_ended_turn: tuple[int, str] | None
    departed_actor_id: str | None
    ended: bool


class HPDelta(EvaluationModel):
    """Propose an HP change with checked original/result arithmetic."""

    kind: Literal["actor.hp_delta"]
    target_id: Annotated[str, Field(min_length=1)]
    expected_hp: Annotated[int, Field(ge=0)]
    amount: int
    resulting_hp: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def arithmetic(self) -> Self:
        """Require the HP Delta result to equal original HP plus the proposed amount."""
        if self.expected_hp + self.amount != self.resulting_hp:
            raise ValueError("HP delta arithmetic mismatch")
        return self


class TempHPSet(EvaluationModel):
    """Propose a guarded temporary-HP replacement."""

    kind: Literal["actor.temp_hp_set"]
    target_id: Annotated[str, Field(min_length=1)]
    expected_temp_hp: Annotated[int, Field(ge=0)]
    temp_hp: Annotated[int, Field(ge=0)]


class DeathStateUpdate(EvaluationModel):
    """Propose a guarded death-save/life-state replacement."""

    kind: Literal["actor.death_state_update"]
    target_id: Annotated[str, Field(min_length=1)]
    expected: DeathState
    value: DeathState


class ConditionsUpdate(EvaluationModel):
    """Propose replacement of an actor's guarded condition collection."""

    kind: Literal["actor.conditions_update"]
    target_id: Annotated[str, Field(min_length=1)]
    expected: tuple[ConditionRecord, ...]
    value: tuple[ConditionRecord, ...]


class DamageAttributionUpdate(EvaluationModel):
    """Propose a guarded update to last-damage attribution."""

    kind: Literal["actor.damage_attribution_update"]
    target_id: Annotated[str, Field(min_length=1)]
    expected: str | None
    value: str | None


class ActionBudgetUpdate(EvaluationModel):
    """Propose replacement of guarded action/attack budgets."""

    kind: Literal["combat.action_budget_update"]
    actor_id: Annotated[str, Field(min_length=1)]
    expected: AttackBudgetState
    value: AttackBudgetState


class TurnUpdate(EvaluationModel):
    """Propose a guarded turn/round transition."""

    kind: Literal["combat.turn_update"]
    combat_id: Annotated[str, Field(min_length=1)]
    expected: TurnState
    value: TurnState


class MovementLedgerUpdate(EvaluationModel):
    """Propose a guarded movement expenditure ledger transition."""

    kind: Literal["combat.movement_ledger_update"]
    actor_id: Annotated[str, Field(min_length=1)]
    expected: MovementLedgerState
    value: MovementLedgerState


class PositionUpdate(EvaluationModel):
    """One computed route, fenced by scene/combat/actor and the old cell."""

    kind: Literal["combat.position_update"]
    combat_id: Annotated[str, Field(min_length=1)]
    scene_id: Annotated[str, Field(min_length=1)]
    actor_id: Annotated[str, Field(min_length=1)]
    expected: str
    value: str
    path: Annotated[tuple[str, ...], Field(min_length=2)]

    @model_validator(mode="after")
    def route_identity(self) -> Self:
        """Validate route endpoints and canonical cells against the guarded position
        change.
        """
        from dnd5e_engine.spatial import canonical_cell_id

        if (
            self.path[0] != self.expected
            or self.path[-1] != self.value
            or self.expected == self.value
        ):
            raise ValueError("position route endpoints disagree")
        if any(canonical_cell_id(cell) != cell for cell in self.path):
            raise ValueError("position route cells must be canonical")
        return self


class DamageSequenceUpdate(EvaluationModel):
    """Propose advancement of the guarded damage-instance sequence."""

    kind: Literal["combat.damage_sequence_update"]
    combat_id: Annotated[str, Field(min_length=1)]
    expected: Annotated[int, Field(ge=0)]
    value: Annotated[int, Field(ge=0)]


class ProcessedDamageUpdate(EvaluationModel):
    """Propose a guarded processed-damage identity set replacement."""

    kind: Literal["combat.processed_damage_update"]
    combat_id: Annotated[str, Field(min_length=1)]
    expected: frozenset[tuple[str, str]]
    value: frozenset[tuple[str, str]]


class DeathLedgerUpdate(EvaluationModel):
    """Propose a guarded combat death ledger replacement."""

    kind: Literal["combat.death_ledger_update"]
    combat_id: Annotated[str, Field(min_length=1)]
    expected_dead_ids: frozenset[str]
    dead_ids: frozenset[str]
    expected_records: tuple[DeathRecord, ...]
    records: tuple[DeathRecord, ...]


class HistoricalCombatOutcome(EvaluationModel):
    """Read-only balances/deaths already committed before closure; never mutations."""

    deaths: tuple[ClosureDeath, ...]
    residual_hp: dict[str, Annotated[int, Field(ge=0)]]
    residual_temp_hp: dict[str, Annotated[int, Field(gt=0)]]
    expended_resources: dict[str, dict[str, Annotated[int, Field(ge=0)]]]
    loot_drops: tuple[()]  # No loot operation is admitted by this version.


class CombatClose(EvaluationModel):
    """Only ended and XP increments mutate state, atomically under both fences."""

    kind: Literal["combat.close"]
    combat_id: Annotated[str, Field(min_length=1)]
    expected_ended: Literal[False]
    ended: Literal[True]
    reason: Literal["victory", "defeat_tpk", "forced"]
    condition_id: Annotated[str, Field(min_length=1, max_length=256)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    xp_increments: dict[str, Annotated[int, Field(gt=0)]]
    historical: HistoricalCombatOutcome


class InventoryConsume(EvaluationModel):
    """Propose consuming a unit while preserving inventory identity and ownership."""

    kind: Literal["inventory.consume"]
    expected: InventoryEntry
    value: InventoryEntry
    amount: Annotated[int, Field(ge=1, le=1)]

    @model_validator(mode="after")
    def consume_one_unit(self) -> Self:
        """Require item consumption to preserve identity, ownership, access and remaining
        charges.
        """
        if self.expected.quantity < 1 or self.expected.charges_remaining_per_unit != 1:
            raise ValueError("consume requires an available single-use unit")
        if not self.expected.accessible or self.value != self.expected.model_copy(
            update={"quantity": self.expected.quantity - self.amount}
        ):
            raise ValueError(
                "consume must preserve owner, identity, access and remaining-unit charges"
            )
        return self


class InventorySpendCharge(EvaluationModel):
    """Propose spending charges on one accessible instance, including reviewed terminal loss."""

    kind: Literal["inventory.spend_charge"]
    expected: InventoryEntry
    value: InventoryEntry
    amount: Annotated[int, Field(ge=1)]

    @model_validator(mode="after")
    def spend_charge(self) -> Self:
        """Check the original balance and preserve every fact except charges."""
        if not self.expected.accessible or self.expected.quantity != 1:
            raise ValueError("charge spending requires one accessible unit")
        balance = self.expected.charges_remaining_per_unit - self.amount
        if (
            balance < 0
            or (balance != 0 and self.value.quantity != 1)
            or self.value.quantity not in (0, 1)
            or self.value
            != self.expected.model_copy(
                update={"charges_remaining_per_unit": balance, "quantity": self.value.quantity}
            )
        ):
            raise ValueError("charge spending must only reduce the selected unit's balance")
        return self


class InitialActorState(EvaluationModel):
    """Describe actor mechanics produced by fresh combat initialization."""

    initiative: int
    budget: AttackBudgetState


class InitialActorUpdate(EvaluationModel):
    """Propose an actor's guarded initialization transition."""

    actor_id: Annotated[str, Field(min_length=1)]
    expected: InitialActorState
    value: InitialActorState


class CombatCreationCandidate(EvaluationModel):
    """Local closed creation proposal, never a whole-world replacement."""

    kind: Literal["combat.create_candidate"]
    expected_absent: Literal[True]
    expected_setup: CombatSetupState
    value: CombatState
    actor_updates: tuple[InitialActorUpdate, ...]

    @model_validator(mode="after")
    def initial_components(self) -> Self:
        """Require a complete fresh combat component consistent with initialization inputs."""
        from dnd5e_engine.evaluation_initial_state import initial_combat_state

        ids = self.expected_setup.roll_order
        if (
            self.expected_setup.timed_activities != self.value.timed_activities
            or self.expected_setup.persistent_areas != self.value.persistent_areas
            or self.expected_setup.combat_objects != self.value.combat_objects
            or tuple(update.actor_id for update in self.actor_updates) != ids
            or set(self.value.initiative_ids) != set(ids)
            or self.value != initial_combat_state(self.expected_setup, self.value.initiative_ids)
        ):
            raise ValueError("creation candidate is not a complete fresh combat component")
        return self


class ResourceUpdate(EvaluationModel):
    """Propose a resource balance change preserving pool identity and capacity."""

    kind: Literal["resource.update"]
    owner_id: Annotated[str, Field(min_length=1)]
    pool_id: Annotated[str, Field(min_length=1)]
    expected: ResourcePool
    value: ResourcePool
    amount: int

    @model_validator(mode="after")
    def owned_transition(self) -> Self:
        """Require a resource transition to preserve identity/capacity and valid
        arithmetic.
        """
        if (
            self.owner_id != self.expected.owner_id
            or self.pool_id != self.expected.pool_id
            or self.expected.model_dump(exclude={"current"})
            != self.value.model_dump(exclude={"current"})
            or self.expected.current + self.amount != self.value.current
        ):
            raise ValueError("resource update changes identity/capacity or has invalid arithmetic")
        return self


class WorldRestEffectEnd(EvaluationModel):
    """End exact recipient effects at a completed rest and adopt its final HP once."""

    kind: Literal["world.rest_effect_end"] = "world.rest_effect_end"
    expected: tuple[EffectState, ...] = Field(min_length=1)
    completed_at_tick: int = Field(ge=1)
    hp: PairedHPTransition | None


class WorldEffectCreate(EvaluationModel):
    """Propose temporary passive state while guarding against existing instances."""

    kind: Literal["world.effect_create"]
    expected_absent: Literal[True]
    value: WorldEffectApplication

    @model_validator(mode="after")
    def world_time_passive(self) -> Self:
        """Require elapsed passive state or a concentration marker with no modifiers."""
        effect = self.value.effect
        expected_flags = {"concentration": True} if self.value.concentration else {}
        invisible = (
            effect.id == "effect:invisibility"
            and effect.statuses == {"invisible"}
            and not effect.changes
            and self.value.concentration
        )
        concentration_anchor = (
            not effect.statuses and not effect.changes and self.value.concentration
        )
        ward_rounds = (
            self.value.concentration
            and effect.duration.seconds == 60
            and (effect.id, effect.duration.rounds) in {("effect:blessed", 10), ("effect:bane", 1)}
        )
        if (
            effect.disabled
            or effect.transfer
            or effect.flags != expected_flags
            or effect.action_policy is not None
            or effect.lifecycle is not None
            or effect.end_effects
            or (
                not invisible
                and not concentration_anchor
                and (effect.statuses or not effect.changes)
            )
            or (effect.duration.rounds is not None and not ward_rounds)
            or effect.duration.turns is not None
            or effect.duration.start_round is not None
            or effect.duration.start_turn is not None
        ):
            raise ValueError("world effect creation requires a world-time-only passive effect")
        return self


class CombatEffectCreate(EvaluationModel):
    """Propose creation of one effect with its initial clock and condition lineage."""

    kind: Literal["combat.effect_create"]
    combat_id: Annotated[str, Field(min_length=1)]
    identity: tuple[str, str, str]
    expected_absent: Literal[True]
    effect: EffectState
    lifecycle: LifecycleRecord
    lineage: ConditionLink

    @model_validator(mode="after")
    def complete_application(self) -> Self:
        """Require coherent identities, application clock and initial lineage."""
        effect = self.effect
        clock = self.lifecycle.state
        if (
            not all(self.identity)
            or self.identity != (effect.target_id, effect.id, effect.origin)
            or effect.lifecycle is None
            or effect.disabled
            or effect.transfer
            or self.lineage.identity != self.identity
            or len(set(self.lineage.statuses)) != len(self.lineage.statuses)
            or set(self.lineage.statuses) != effect.statuses
            or clock.applied_turn_serial < 0
            or clock.applied_round < 1
            or self.lifecycle
            != application_clock(effect, clock.applied_turn_serial, clock.applied_round)
        ):
            raise ValueError("combat effect creation requires an initial, coherent effect graph")
        return self


class CombatDurationClockUpdate(EvaluationModel):
    """Propose consumption or expiration of one already converted effect clock."""

    kind: Literal["combat.duration_clock_update"]
    combat_id: Annotated[str, Field(min_length=1)]
    expected: CombatDurationClock
    value: CombatDurationClock | None

    @model_validator(mode="after")
    def consumed(self) -> Self:
        """Require retained clocks to preserve identity and move forward."""
        previous, current = self.expected, self.value
        if current is not None and (
            (current.identity, current.anchor_actor_id, current.phase)
            != (previous.identity, previous.anchor_actor_id, previous.phase)
            or current.remaining_rounds >= previous.remaining_rounds
            or current.last_consumed_turn_serial is None
            or (
                previous.last_consumed_turn_serial is not None
                and current.last_consumed_turn_serial <= previous.last_consumed_turn_serial
            )
        ):
            raise ValueError("combat duration update must advance the same clock")
        return self


class EffectLifecycleUpdate(EvaluationModel):
    """Local C-15 candidate: atomic selected effect/clock/lineage transition."""

    kind: Literal["combat.effect_lifecycle_update"]
    combat_id: Annotated[str, Field(min_length=1)]
    identity: tuple[str, str, str]
    expected_effect: EffectState
    effect: EffectState | None
    expected_lifecycle: LifecycleRecord | None
    lifecycle: LifecycleRecord | None
    expected_lineage: ConditionLink
    lineage: ConditionLink | None

    @model_validator(mode="after")
    def complete_identity(self) -> Self:
        """Require atomic, identity-consistent effect, clock and lineage transitions."""
        effect = self.expected_effect
        if self.expected_lifecycle is None:
            from dnd5e_engine.concentration_rules import concentration_anchor
            from dnd5e_engine.evaluation_effects import effect_state

            spell = get_default_ruleset().get_spell("hold-person")
            assert spell is not None
            if (
                effect != effect_state(concentration_anchor(spell, effect.target_id))
                or self.identity != (effect.target_id, effect.id, effect.origin)
                or self.expected_lineage.identity != self.identity
                or self.expected_lineage.statuses
                or any(v is not None for v in (self.effect, self.lifecycle, self.lineage))
            ):
                raise ValueError(
                    "clock-free transition only removes the complete Hold Person anchor"
                )
            return self
        if (
            self.identity != (effect.target_id, effect.id, effect.origin)
            or self.expected_lifecycle.identity != self.identity
            or self.expected_lifecycle.state.identity != self.identity
            or self.expected_lineage.identity != self.identity
        ):
            raise ValueError("effect transition expected identities differ")
        removed = (self.effect is None, self.lifecycle is None, self.lineage is None)
        if any(removed) and not all(removed):
            raise ValueError("effect, clock and lineage must be removed atomically")
        if self.effect is not None:
            assert self.lifecycle is not None
            assert self.lineage is not None
            old, new = self.expected_lifecycle.state, self.lifecycle.state
            from dataclasses import replace

            if (
                self.effect != self.expected_effect
                or self.lineage != self.expected_lineage
                or self.lifecycle.identity != self.identity
                or new.last_repeat_turn_serial is None
                or new.last_repeat_turn_serial < old.applied_turn_serial
                or (
                    old.last_repeat_turn_serial is not None
                    and new.last_repeat_turn_serial <= old.last_repeat_turn_serial
                )
                or new != replace(old, last_repeat_turn_serial=new.last_repeat_turn_serial)
            ):
                raise ValueError("retained effect may only advance its repeat clock")
        return self


class ConcentrationUpdate(EvaluationModel):
    """Local C-15 candidate: guarded subset retention, one duration tick or removal."""

    kind: Literal["combat.concentration_update"]
    combat_id: Annotated[str, Field(min_length=1)]
    source_id: Annotated[str, Field(min_length=1)]
    expected_effect_id: Annotated[str, Field(min_length=1)]
    expected_chain: tuple[tuple[str, str, str], ...]
    expected_rounds: Annotated[int, Field(gt=0)]
    effect_id: Annotated[str, Field(min_length=1)] | None
    chain: tuple[tuple[str, str, str], ...]
    rounds: Annotated[int, Field(gt=0)] | None

    @model_validator(mode="after")
    def closed_transition(self) -> Self:
        """Validate the enclosing component's guarded, closed state transition."""
        if (
            not self.expected_chain
            or len(set(self.expected_chain)) != len(self.expected_chain)
            or any(i[1] != self.expected_effect_id for i in self.expected_chain)
        ):
            raise ValueError("concentration transition requires the complete unique source chain")
        if not self.chain:
            if self.effect_id is not None or self.rounds is not None:
                raise ValueError("final concentration removal must clear all source facts")
        elif (
            self.effect_id != self.expected_effect_id
            or self.rounds not in (self.expected_rounds, self.expected_rounds - 1)
            or len(set(self.chain)) != len(self.chain)
            or self.chain != tuple(i for i in self.expected_chain if i in self.chain)
            or (self.chain == self.expected_chain and self.rounds == self.expected_rounds)
        ):
            raise ValueError(
                "retained concentration may only remove targets or tick one source turn"
            )
        return self


class SlotSpendLedgerUpdate(EvaluationModel):
    """One rule-priced slot spend, with complete existing owner ledger guard."""

    kind: Literal["combat.slot_spend_update"]
    combat_id: Annotated[str, Field(min_length=1)]
    owner_id: Annotated[str, Field(min_length=1)]
    slot_kind: Literal["spell_slot", "pact_slot"]
    level: Annotated[int, Field(ge=1, le=9)]
    expected: dict[str, Annotated[int, Field(ge=0)]] | None
    value: dict[str, Annotated[int, Field(ge=0)]]

    @model_validator(mode="after")
    def one_spend(self) -> Self:
        """Require the slot ledger to record exactly one additional owned slot spend."""
        prior = dict(self.expected or {})
        key = f"{self.slot_kind}:{self.level}"
        prior[key] = prior.get(key, 0) + 1
        if self.value != prior:
            raise ValueError("slot ledger must record exactly one owned slot")
        return self


class PendingReactionUpdate(EvaluationModel):
    """Consume one complete existing declaration, never create a new policy."""

    kind: Literal["combat.pending_reaction_update"]
    combat_id: Annotated[str, Field(min_length=1)]
    owner_id: Annotated[str, Field(min_length=1)]
    expected: tuple[PredeclaredReactionState, ...]
    value: tuple[PredeclaredReactionState, ...]

    @model_validator(mode="after")
    def one_existing_declaration(self) -> Self:
        """Require consumption of exactly one guarded reaction declaration."""
        if len(self.expected) != 1 or self.expected[0].owner_id != self.owner_id or self.value:
            raise ValueError("bounded reaction update consumes exactly one guarded declaration")
        return self


class SapMark(EvaluationModel):
    """Associate a Sap source with its target in the mechanical state."""

    target_id: Annotated[str, Field(min_length=1)]
    source_id: Annotated[str, Field(min_length=1)]
    expires: Literal["source_next_turn_start"]
    consumes: Literal["target_next_attack_roll"]


class SapMarksUpdate(EvaluationModel):
    """Closed nonstacking Sap component with complete old/new values and references."""

    kind: Literal["combat.sap_marks_update"]
    combat_id: Annotated[str, Field(min_length=1)]
    actor_ids: tuple[str, ...]
    expected: tuple[SapMark, ...]
    value: tuple[SapMark, ...]

    @model_validator(mode="after")
    def closure(self) -> Self:
        """Validate complete component references and cross-field invariants."""
        ids = set(self.actor_ids)
        if not ids or len(ids) != len(self.actor_ids):
            raise ValueError("Sap requires a unique nonempty actor roster")
        for marks in (self.expected, self.value):
            if len({m.target_id for m in marks}) != len(marks) or any(
                m.target_id == m.source_id or not {m.target_id, m.source_id} <= ids for m in marks
            ):
                raise ValueError(
                    "Sap marks must be nonstacking and reference distinct present actors"
                )
        if self.expected == self.value:
            raise ValueError("Sap component update must change its value")
        return self


StateDeltaOperation = Annotated[
    HPDelta
    | TempHPSet
    | DeathStateUpdate
    | ConditionsUpdate
    | DamageAttributionUpdate
    | ActionBudgetUpdate
    | TurnUpdate
    | MovementLedgerUpdate
    | PositionUpdate
    | DamageSequenceUpdate
    | ProcessedDamageUpdate
    | DeathLedgerUpdate
    | CombatClose
    | InventoryConsume
    | InventorySpendCharge
    | SpellMaterialConsume
    | CombatCreationCandidate
    | ResourceUpdate
    | WorldEffectCreate
    | WorldSpellEnd
    | WorldRestEffectEnd
    | WorldCastActivityBegin
    | WorldEnvironmentalEffectCreate
    | WorldEnvironmentalEffectEnd
    | WorldVisualEffectCreate
    | CombatEffectCreate
    | EffectLifecycleUpdate
    | CombatDurationClockUpdate
    | ConcentrationUpdate
    | SlotSpendLedgerUpdate
    | PendingReactionUpdate
    | SapMarksUpdate
    | HoldPersonGraphCreate
    | HasteGraphCreate
    | EffectFollowUpCreate
    | ShieldStateTransition,
    Field(discriminator="kind"),
]


class StateDelta(EvaluationModel):
    """Group closed, guarded operations for the host to validate and commit later."""

    operations: tuple[StateDeltaOperation, ...]
    expected_world_version: Annotated[int, Field(ge=0)]
