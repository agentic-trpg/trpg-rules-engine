"""Project six effective ability scores from a fixed actor and its effect list."""

from collections.abc import Mapping, Sequence

from dnd5e_engine.evaluation_effects import EffectState
from dnd5e_engine.evaluation_field_selection import selected_field_effects
from dnd5e_engine.rules.character import ABILITY_NAME_BY_CODE

ABILITY_KEYS: dict[str, str] = {str(code): str(name) for code, name in ABILITY_NAME_BY_CODE.items()}
_CHANGE_KEYS = {f"system.abilities.{code}.value" for code in ABILITY_KEYS}
_NUMERIC_MODES = {"add", "multiply", "downgrade", "upgrade", "override"}


def admit_ability_change(change: object) -> bool:
    """Recognize a literal numeric ability change in the bound key vocabulary."""
    key = getattr(change, "key", None)
    mode = getattr(change, "mode", None)
    value = getattr(change, "value", None)
    return (
        key in _CHANGE_KEYS
        and mode in _NUMERIC_MODES
        and (type(value) is int or (type(value) is str and value.strip().lstrip("+-").isdecimal()))
    )


def project_ability_scores(
    base: Mapping[str, int], effects: Sequence[EffectState], target_id: str
) -> dict[str, int]:
    """Fold admitted numeric changes over one target's six persisted base scores.

    Changes use the bound Foundry ability key and priority order. The effect
    projection retains independent instances while selecting reviewed stacking
    groups. Invalid applicable operands fail before the host adopts a read.
    """
    values = {field: base[field] for field in ABILITY_KEYS.values()}
    changes = sorted(
        (
            change
            for effect in selected_field_effects(effects)
            if effect.target_id == target_id and not effect.disabled
            for change in effect.changes
            if change.key in _CHANGE_KEYS
        ),
        key=lambda change: change.priority,
    )
    for change in changes:
        code = change.key.split(".")[2]
        field = ABILITY_KEYS[code]
        if type(change.value) is int:
            operand = change.value
        elif type(change.value) is str and change.value.strip().lstrip("+-").isdecimal():
            operand = int(change.value)
        else:
            raise ValueError(f"Invalid {field} effect operand")
        current = values[field]
        if change.mode == "add":
            value = current + operand
        elif change.mode == "multiply":
            value = current * operand
        elif change.mode == "downgrade":
            value = min(current, operand)
        elif change.mode == "upgrade":
            value = max(current, operand)
        elif change.mode == "override":
            value = operand
        else:
            raise ValueError(f"Unsupported {field} effect mode")
        if value < 1:
            raise ValueError(f"Invalid {field} effect score")
        values[field] = value
    return values
