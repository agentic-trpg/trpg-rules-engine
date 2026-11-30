"""Validate and run the bound instantaneous healing recipe over fixed facts."""

from collections.abc import Callable
from dataclasses import dataclass
from random import Random
from typing import Literal, cast

from dnd5e_srd_data.loader import AssetLoader
from dnd5e_srd_data.schema.monster import MonsterTraitMechanic

from dnd5e_engine.activities.actor_stats import ABILITY_CODES, ability_modifier_of
from dnd5e_engine.activities.arithmetic import evaluate, parse_expression
from dnd5e_engine.activities.heal import HealingModifiers
from dnd5e_engine.damage_rules import healing_balance
from dnd5e_engine.evaluation_actor import combatant
from dnd5e_engine.evaluation_delta import (
    ConditionsUpdate,
    DeathState,
    DeathStateUpdate,
    ResourceUpdate,
)
from dnd5e_engine.evaluation_healing_rule import (
    DICE_COUNT_HANDLERS,
    ApplyHealingStep,
    HealingExecutionRule,
    RollHealingStep,
)
from dnd5e_engine.evaluation_resources import SlotResource
from dnd5e_engine.evaluation_state import CharacterStateV2, CombatSnapshot, NonCombatSnapshot
from dnd5e_engine.events import (
    Ability,
    HealingApplied,
    HealingDieDraw,
    HealingRollDetail,
    RollFixedModifier,
)


@dataclass(frozen=True)
class HealingFactNeed:
    """Identify the missing semantic fact by owner and optional recipient."""

    kind: Literal["spellcasting_modifier", "healing_sources", "life_state"]
    actor_id: str
    target_id: str | None = None


@dataclass(frozen=True)
class HealingFacts:
    """Retain fixed inputs, with None reserved for unknown facts."""

    spellcasting_modifier: int | None = None
    modifiers: HealingModifiers | None = None
    target: CharacterStateV2 | None = None


@dataclass(frozen=True)
class HealingExecution:
    """Return rolled evidence and the resulting capped target HP."""

    event: HealingApplied | None
    resulting_hp: int
    life_changes: tuple[DeathStateUpdate | ConditionsUpdate, ...]


class UnsupportedHealingAmountError(ValueError):
    """Signal a computed magnitude outside the supported healing profile."""


@dataclass(frozen=True)
class PreparedHealing:
    """Reuse the validated recipe and known facts without drawing until execution."""

    rule: HealingExecutionRule
    slot_level: int
    spellcasting_modifier: int
    modifiers: HealingModifiers
    target: CharacterStateV2

    def execute(self, rng: Random) -> HealingExecution:
        """Execute registered steps in bound order against the private RNG."""
        if MonsterTraitMechanic.SWARM in self.target.trait_mechanics:
            return HealingExecution(None, self.target.hp_current, ())
        state = _StepState(self, rng)
        name: str | None = self.rule.entry
        while name is not None:
            step = self.rule.steps[name]
            _STEPS[step.type](step, state)
            name = step.next
        assert state.result is not None
        return state.result


@dataclass
class _StepState:
    """Keep the transient healing roll and outcome within one evaluation."""

    prepared: PreparedHealing
    rng: Random
    roll: HealingApplied | None = None
    result: HealingExecution | None = None


def _roll_healing(step: RollHealingStep | ApplyHealingStep, state: _StepState) -> None:
    """Roll the configured dice and record each draw and fixed addend."""
    assert isinstance(step, RollHealingStep)
    prepared = state.prepared
    args = step.args
    count = DICE_COUNT_HANDLERS[args.count.type](
        args.count.args, prepared.rule.spell_level, prepared.slot_level
    )
    modifiers = prepared.modifiers
    draws: list[tuple[int, int]] = []
    amount = (
        evaluate(
            parse_expression(f"{count}d{args.sides}"),
            state.rng,
            maximize_dice=modifiers.maximize_dice,
            die_draws=None if modifiers.maximize_dice else draws,
        )
        + prepared.spellcasting_modifier
        + modifiers.bonus
    )
    if amount < 0:
        raise UnsupportedHealingAmountError("negative healing is outside this profile")
    state.roll = HealingApplied(
        target_id=prepared.target.entity_id,
        amount=amount,
        roll_detail=None
        if modifiers.maximize_dice
        else HealingRollDetail(
            dice=tuple(HealingDieDraw(die_size=size, face=face) for size, face in draws),
            fixed_addends=(
                RollFixedModifier(source="spell_bonus", value=prepared.spellcasting_modifier),
                RollFixedModifier(source="recipient_bonus", value=modifiers.bonus),
            ),
        ),
    )


def _heal(step: RollHealingStep | ApplyHealingStep, state: _StepState) -> None:
    """Apply the earlier roll to the fixed living recipient's HP limit."""
    assert isinstance(step, ApplyHealingStep)
    assert state.roll is not None
    target = state.prepared.target
    hp = healing_balance(target.hp_current, target.hp_max, state.roll.amount)
    state.result = HealingExecution(state.roll, hp, healing_life_changes(target, hp))


_STEPS: dict[str, Callable[[RollHealingStep | ApplyHealingStep, _StepState], None]] = {
    "roll_healing": _roll_healing,
    "heal": _heal,
}


def prepare_healing_execution(
    rule: HealingExecutionRule,
    actor_id: str,
    target_id: str,
    slot_level: int,
    facts: HealingFacts,
) -> PreparedHealing | tuple[HealingFactNeed, ...]:
    """Return precise missing facts or prepare the complete draw-free execution."""
    if not rule.spell_level <= slot_level <= 9:
        raise ValueError("selected slot is outside the healing rule's casting levels")
    needs = []
    if facts.spellcasting_modifier is None:
        needs.append(HealingFactNeed("spellcasting_modifier", actor_id))
    if facts.modifiers is None:
        needs.append(HealingFactNeed("healing_sources", actor_id, target_id))
    if facts.target is None:
        needs.append(HealingFactNeed("life_state", target_id))
    if needs:
        return tuple(needs)
    assert facts.target is not None
    assert facts.modifiers is not None
    assert facts.spellcasting_modifier is not None
    if (
        facts.target.entity_id != target_id
        or not facts.target.is_alive
        or not 0 <= facts.target.hp_current <= facts.target.hp_max
    ):
        raise ValueError("healing requires the selected living target's HP facts")
    return PreparedHealing(
        rule, slot_level, facts.spellcasting_modifier, facts.modifiers, facts.target
    )


def healing_life_changes(
    target: CharacterStateV2, healed_hp: int
) -> tuple[DeathStateUpdate | ConditionsUpdate, ...]:
    """Propose recovery of a living downed creature without clearing unrelated conditions."""
    if target.hp_current != 0 or healed_hp == 0:
        return ()
    operations: list[DeathStateUpdate | ConditionsUpdate] = []
    if target.death_saves is not None:
        reset = target.death_saves.model_copy(
            update={"successes": 0, "failures": 0, "is_stable": False}
        )
        if reset != target.death_saves:
            operations.append(
                DeathStateUpdate(
                    kind="actor.death_state_update",
                    target_id=target.entity_id,
                    expected=DeathState(is_alive=True, death_saves=target.death_saves),
                    value=DeathState(is_alive=True, death_saves=reset),
                )
            )
    kept = tuple(
        condition
        for condition in target.conditions
        if not (
            condition.condition == "unconscious"
            and condition.source_entity_id == "implied:event"
            and condition.scope == "combat"
            and condition.duration_rounds is None
            and condition.save_dc is None
            and condition.exhaustion_level == 1
            and condition.source_effect_id is None
        )
    )
    if len(kept) != len(target.conditions):
        operations.append(
            ConditionsUpdate(
                kind="actor.conditions_update",
                target_id=target.entity_id,
                expected=tuple(target.conditions),
                value=kept,
            )
        )
    return tuple(operations)


def cure_wounds_facts(
    snapshot: CombatSnapshot | NonCombatSnapshot,
    actor: CharacterStateV2,
    target: CharacterStateV2,
    payment: ResourceUpdate,
    loader: AssetLoader,
    *,
    modifiers: HealingModifiers | None = None,
) -> HealingFacts:
    """Resolve healing inputs from the verified casting, actor, and effect facts."""
    from dnd5e_engine.evaluation_exploration_healing import exploration_healing_maximizes

    ability = actor.spellcasting_ability
    modifier = (
        ability_modifier_of(combatant(actor), cast(Ability, ability))
        if ability in ABILITY_CODES
        else None
    )
    # This feature applies when a slotted spell restores HP on the caster's turn.
    bonus = (
        2 + payment.expected.level
        if isinstance(payment.expected, SlotResource)
        and payment.expected.kind == "spell_slot"
        and actor.subclass_slug == "life"
        and "disciple-of-life" in (actor.granted_features or ())
        else 0
    )
    return HealingFacts(
        modifier,
        modifiers
        if modifiers is not None
        else HealingModifiers(
            bonus=bonus,
            maximize_dice=exploration_healing_maximizes(
                snapshot, actor.entity_id, target.entity_id, loader
            ),
        ),
        target,
    )
