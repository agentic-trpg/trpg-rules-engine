"""Convert a bound World Clock effect to a clock counting matching Turn boundaries."""

from typing import Annotated, Self

from pydantic import Field

from dnd5e_engine.effect_lifecycle import EffectIdentity
from dnd5e_engine.evaluation_base import EvaluationModel
from dnd5e_engine.evaluation_ruleset import FrozenRuleset, TurnClockPhase


class CombatDurationClock(EvaluationModel):
    """Track an elapsed effect while its World Clock deadline is suspended.

    The host retains the effect and its application facts. The single effective
    clock during combat advances only at the specified actor's actual boundary.
    """

    identity: EffectIdentity
    anchor_actor_id: Annotated[str, Field(min_length=1)]
    phase: TurnClockPhase
    remaining_rounds: Annotated[int, Field(gt=0)]
    last_consumed_turn_serial: Annotated[int, Field(ge=0)] | None = None

    def consume(self, *, actor_id: str, phase: TurnClockPhase, turn_serial: int) -> Self | None:
        """Consume an actual matching boundary once, after its effect is still active.

        Earlier and repeated boundaries leave this clock unchanged. Returning
        None means the duration is exhausted and the effect must end.
        """
        if self.anchor_actor_id != actor_id or self.phase != phase:
            return self
        if turn_serial < 0:
            raise ValueError("actual Turn serial must be nonnegative")
        if self.last_consumed_turn_serial is not None and (
            turn_serial <= self.last_consumed_turn_serial
        ):
            return self
        if self.remaining_rounds == 1:
            return None
        return self.model_copy(
            update={
                "remaining_rounds": self.remaining_rounds - 1,
                "last_consumed_turn_serial": turn_serial,
            }
        )

    def remaining_seconds(self, ruleset: FrozenRuleset) -> int:
        """Calculate a fresh elapsed duration from the bound Combat Round length."""
        return self.remaining_rounds * ruleset.round_duration_seconds


def convert_elapsed_duration(
    ruleset: FrozenRuleset,
    *,
    spell_id: str,
    identity: EffectIdentity,
    source_actor_id: str,
    remaining_seconds: int,
) -> CombatDurationClock | None:
    """Convert fixed remaining seconds from an admitted elapsed spell application.

    An absent declaration or elapsed deadline creates no combat clock. The
    consumer supplies the exact application facts and only processes actual
    boundaries after conversion, including a still-upcoming current TurnEnd.
    """
    declaration = ruleset.spell_turn_clock(spell_id)
    if declaration is None or remaining_seconds <= 0:
        return None
    round_seconds = ruleset.round_duration_seconds
    return CombatDurationClock(
        identity=identity,
        anchor_actor_id=source_actor_id if declaration.anchor == "source" else identity[0],
        phase=declaration.phase,
        remaining_rounds=(remaining_seconds + round_seconds - 1) // round_seconds,
    )
