"""Parse and validate the detached recipe before ruleset admission."""

from functools import cache
from importlib.resources import files
from typing import Annotated, Literal

from pydantic import Field, model_validator

from dnd5e_engine.evaluation_base import EvaluationModel


class SpellLevelRef(EvaluationModel):
    """Reference the base level of the bound spell."""

    ref: Literal["rule.spell_level"]


class SlotLevelRef(EvaluationModel):
    """Reference the verified level of the selected slot."""

    ref: Literal["input.slot_level"]


class SpellModifierRef(EvaluationModel):
    """Reference the caster's fixed spellcasting modifier."""

    ref: Literal["input.spellcasting_modifier"]


class TargetRef(EvaluationModel):
    """Reference the authorized recipient."""

    ref: Literal["input.target_id"]


class HealingAmountRef(EvaluationModel):
    """Reference the amount produced by an earlier healing roll."""

    ref: Annotated[str, Field(pattern=r"^results\.[a-z_][a-z0-9_]*\.amount$")]


class DiceCountArgs(EvaluationModel):
    """Describe the bounded dice count calculation for a higher-level slot."""

    base: Annotated[int, Field(ge=1, le=100)]
    per_slot_above_spell_level: Annotated[int, Field(ge=0, le=100)]
    spell_level: SpellLevelRef
    slot_level: SlotLevelRef


class DiceCountBySlot(EvaluationModel):
    """Select the registered slot-level dice count calculation."""

    type: Literal["dice_count_by_slot_level"]
    args: DiceCountArgs


class RollHealingArgs(EvaluationModel):
    """Describe the additive healing roll and its fixed caster bonus."""

    count: DiceCountBySlot
    sides: Annotated[int, Field(ge=2, le=100)]
    bonus: SpellModifierRef


class ApplyHealingArgs(EvaluationModel):
    """Tie a recipient to the preceding roll's proposed healing."""

    target_id: TargetRef
    amount: HealingAmountRef


class RollHealingStep(EvaluationModel):
    """Select and order the registered healing roll."""

    type: Literal["roll_healing"]
    args: RollHealingArgs
    next: str


class ApplyHealingStep(EvaluationModel):
    """Select the terminal healing adoption step."""

    type: Literal["heal"]
    args: ApplyHealingArgs
    next: None


class HealingExecutionRule(EvaluationModel):
    """An admitted dice roll followed by a single healing step."""

    rule_id: Literal["cure-wounds"]
    spell_level: Literal[1]
    entry: str
    steps: dict[str, Annotated[RollHealingStep | ApplyHealingStep, Field(discriminator="type")]]

    @model_validator(mode="after")
    def validate_flow(self) -> "HealingExecutionRule":
        """Validate registered types, reachability, order and the result reference."""
        roll = self.steps.get(self.entry)
        if roll is None or roll.type != "roll_healing":
            raise ValueError("healing entry must select a registered roll step")
        heal = self.steps.get(roll.next)
        if len(self.steps) != 2 or not isinstance(heal, ApplyHealingStep):
            raise ValueError("healing roll must lead to one registered terminal heal step")
        if heal.args.amount.ref != f"results.{self.entry}.amount":
            raise ValueError("heal amount must reference the preceding healing roll")
        count = roll.args.count
        if (
            count.type not in DICE_COUNT_HANDLERS
            or DICE_COUNT_HANDLERS[count.type](count.args, self.spell_level, 9) > 100
        ):
            raise ValueError("healing dice count is unsupported for higher slots")
        return self


@cache
def _bundled_healing_execution() -> HealingExecutionRule:
    """Parse the bundled recipe once, before producing its bound revision."""
    data = files("dnd5e_engine").joinpath("rules_data", "cure-wounds.json").read_bytes()
    return HealingExecutionRule.model_validate_json(data)


def bundled_healing_execution() -> HealingExecutionRule:
    """Read a detached copy of the standard Cure Wounds execution recipe."""
    return _bundled_healing_execution().model_copy(deep=True)


def _count_by_slot(args: DiceCountArgs, spell_level: int, slot_level: int) -> int:
    """Increase the configured base count for each slot above the bound base level."""
    return args.base + args.per_slot_above_spell_level * (slot_level - spell_level)


DICE_COUNT_HANDLERS = {"dice_count_by_slot_level": _count_by_slot}
