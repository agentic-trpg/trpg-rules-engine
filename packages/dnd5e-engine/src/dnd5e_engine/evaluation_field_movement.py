"""Project fixed actor movement facts through typed ongoing source changes."""

from collections.abc import Sequence
from typing import Protocol

from dnd5e_srd_data.schema.common import PassiveEffectChange

from dnd5e_engine.activities.passive_stats import interpret_passive_stats
from dnd5e_engine.evaluation_effects import EffectState
from dnd5e_engine.evaluation_field_selection import selected_field_effects
from dnd5e_engine.movement import EffectiveSpeeds, SpeedModifier, project_speeds

_MODES = ("climb", "swim", "fly", "burrow")
_PREFIX = "system.attributes.movement."
_PASSIVE_MODES = {"add": 2, "upgrade": 4}


class MovementModes(Protocol):
    """Read the four shared speeds from either fixed state or working combatant."""

    @property
    def climb(self) -> int | None: ...

    @property
    def swim(self) -> int | None: ...

    @property
    def fly(self) -> int | None: ...

    @property
    def burrow(self) -> int | None: ...


def current_speeds(
    base_speed: int,
    movement_modes: MovementModes,
    effects: Sequence[EffectState],
    target_id: str,
    *,
    condition_names: Sequence[str] = (),
    exhaustion_level: int = 0,
    modifiers: Sequence[SpeedModifier] = (),
) -> EffectiveSpeeds:
    """Use the shared interpreter and five-mode projector for one fixed target.

    A base special speed is seeded before active grants, preserving unchanged
    modes. The existing condition projector locks speeds after the source fold.
    Unreviewed passive modes fail instead of silently losing a contribution.
    """
    changes = [
        PassiveEffectChange(key=f"{_PREFIX}{mode}", mode=4, value=str(value))
        for mode in _MODES
        if (value := getattr(movement_modes, mode)) is not None
    ]
    for effect in selected_field_effects(tuple(e for e in effects if e.target_id == target_id)):
        if effect.disabled:
            continue
        for change in effect.changes:
            if not change.key.startswith(_PREFIX):
                continue
            if change.mode not in _PASSIVE_MODES or not isinstance(change.value, str):
                raise ValueError("unsupported ongoing movement change")
            changes.append(
                PassiveEffectChange(
                    key=change.key,
                    mode=_PASSIVE_MODES[change.mode],
                    value=change.value,
                    priority=change.priority,
                )
            )
    stats = interpret_passive_stats(
        changes=changes,
        trait_grants=(),
        species_senses=None,
        species_base_speed=base_speed,
    )
    if stats.skipped_keys:
        raise ValueError("unsupported ongoing movement change")
    return project_speeds(
        base_speed + stats.walk_speed_bonus,
        stats.movement_modes,
        condition_names=condition_names,
        exhaustion_level=exhaustion_level,
        modifiers=modifiers,
    )
