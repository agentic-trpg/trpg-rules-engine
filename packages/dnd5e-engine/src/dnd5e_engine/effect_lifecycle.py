"""Closed, immutable effect lifecycle contracts and combat clock state.

No events, source prose, RNG, or mutable combat state are inspected here.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from dnd5e_srd_data.schema.lifecycle import EffectLifecycleSpec, OneUseModifier
from pydantic import BaseModel, ConfigDict, model_validator

from dnd5e_engine.effect_identity import (
    EffectIdentity as EffectIdentity,
)
from dnd5e_engine.effect_identity import (
    allocate_effect_instance_id as allocate_effect_instance_id,
)
from dnd5e_engine.effect_identity import (
    effect_identity as effect_identity,
)
from dnd5e_engine.effect_identity import (
    effect_reference as effect_reference,
)
from dnd5e_engine.types.conditions import ActiveCondition, ConditionScope


def conditions_after_effect_application(
    conditions: Sequence[ActiveCondition],
    effect_id: str,
    statuses: Collection[str],
    *,
    scope: ConditionScope = "combat",
) -> tuple[list[ActiveCondition], list[str]]:
    """Project accepted statuses and newly present names in the effect's scope."""
    existing_names = {c.condition for c in conditions}
    existing_keys = {(c.condition, c.source_effect_id) for c in conditions}
    value = list(conditions)
    added = []
    for status in statuses:
        if (status, effect_id) in existing_keys:
            continue
        value.append(
            ActiveCondition(
                condition=status,
                source_entity_id="implied:effect",
                scope=scope,
                source_effect_id=effect_id,
            )
        )
        if status not in existing_names:
            added.append(status)
    return value, added


def conditions_after_effect_expiry(
    conditions: Sequence[ActiveCondition],
    effect_id: str,
    statuses: Collection[str],
    shared_id_statuses: Collection[str],
) -> list[ActiveCondition]:
    """Original lineage filter, shared by Legacy and independent lifecycle folds."""
    return [
        ac
        for ac in conditions
        if not (
            ac.source_effect_id == effect_id
            and ac.condition in statuses
            and ac.condition not in shared_id_statuses
        )
    ]


EffectSourceKind = Literal["spell", "feature", "item", "monster"]


def concentration_rounds_after_turn_end(remaining: int) -> int | None:
    """Original caster-turn cap: the cast turn counts, with no RNG."""
    return remaining - 1 if remaining > 1 else None


def concentration_chain_after_expiry[Identity: EffectIdentity](
    chain: Sequence[Identity], identity: EffectIdentity
) -> tuple[Identity, ...]:
    """Original full-identity lineage filter; only the final removal ends the source."""
    return tuple(entry for entry in chain if entry != identity)


class EffectLifecycleApplication(BaseModel):
    """Apply-time capture, carried by the authoritative EffectApplied event."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    spec: EffectLifecycleSpec
    source_id: str
    source_kind: EffectSourceKind
    source_slug: str
    activity_id: str
    save_ability: Literal["str", "dex", "con", "int", "wis", "cha"] | None = None
    save_dc: int | None = None
    is_magical: bool = False

    @model_validator(mode="after")
    def _repeat_has_captured_save(self) -> EffectLifecycleApplication:
        """Check whether repeat-save mechanics have the required captured inputs."""
        if self.spec.repeat_save is not None and (
            self.save_ability is None or self.save_dc is None
        ):
            raise ValueError("repeat save requires an original save ability and DC")
        return self


@dataclass(frozen=True)
class OngoingEffectLifecycle:
    """One full-identity registration. Repeat and duration clocks are separate.

    A finite N-round cap expires at target turn-end in application round + N.
    This combat rounding convention never counts the partial application round
    as a full round, and survives a non-concentration source leaving combat.
    """

    identity: EffectIdentity
    application: EffectLifecycleApplication
    applied_turn_serial: int
    applied_round: int
    expires_round: int | None = None
    expiry_actor_id: str | None = None
    last_repeat_turn_serial: int | None = None
    remaining_one_use_modifiers: tuple[OneUseModifier, ...] = ()

    @classmethod
    def from_application(
        cls,
        identity: EffectIdentity,
        application: EffectLifecycleApplication,
        turn_serial: int,
        round_number: int,
    ) -> OngoingEffectLifecycle:
        """Build lifecycle state from the captured effect application."""
        spec = application.spec
        boundary = spec.expiry_boundary
        return cls(
            identity=identity,
            application=application,
            applied_turn_serial=turn_serial,
            applied_round=round_number,
            expires_round=round_number + spec.maximum_rounds if spec.maximum_rounds else None,
            remaining_one_use_modifiers=spec.one_use_modifiers,
            expiry_actor_id=(
                application.source_id if boundary.startswith("source_") else identity[0]
            )
            if boundary
            else None,
        )

    def repeats_at(self, actor_id: str, turn_serial: int) -> bool:
        """Check whether the effect repeats at this turn boundary."""
        return (
            self.identity[0] == actor_id
            and self.application.spec.repeat_save is not None
            and self.last_repeat_turn_serial != turn_serial
        )

    def repeated(self, turn_serial: int) -> OngoingEffectLifecycle:
        """Return lifecycle state with the completed repeat recorded."""
        return replace(self, last_repeat_turn_serial=turn_serial)

    def expires_at(
        self, actor_id: str, phase: Literal["start", "end"], turn_serial: int, round_number: int
    ) -> bool:
        """Check whether the effect expires at the supplied lifecycle boundary."""
        boundary = self.application.spec.expiry_boundary
        if (
            boundary is not None
            and self.expiry_actor_id == actor_id
            and boundary.endswith(f"turn_{phase}")
            and turn_serial > self.applied_turn_serial
        ):
            return True
        return (
            phase == "end"
            and actor_id == self.identity[0]
            and self.expires_round is not None
            and round_number >= self.expires_round
        )

    def expires_at_anchor_death(self, actor_id: str) -> bool:
        """End deadlines that require the dead actor's specified actual Turn."""
        return (
            self.application.spec.expiry_boundary is not None and self.expiry_actor_id == actor_id
        ) or (self.expires_round is not None and self.identity[0] == actor_id)
