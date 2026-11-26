"""Admit one target's reviewed Hold Person and Cunning Strike Poison at TurnEnd.

The two existing rule profiles are checked independently after removing only the
other complete effect graph. Resolution still uses the fixed full authority list.
"""

from __future__ import annotations

from random import Random
from typing import cast

from dnd5e_srd_data.loader import AssetLoader

from dnd5e_engine.effect_lifecycle import EffectIdentity
from dnd5e_engine.evaluation_concentration import concentration_delta
from dnd5e_engine.evaluation_delta import (
    ConcentrationUpdate,
    EffectLifecycleUpdate,
    StateDelta,
)
from dnd5e_engine.evaluation_effect_turn import (
    EffectTurnComputation,
    _clock_failure,
    _definition_failure,
    _poison_condition_failure,
    effect_turn_delta,
)
from dnd5e_engine.evaluation_effects import EffectState
from dnd5e_engine.evaluation_hold_turn import HoldTurnComputation, hold_turn_support_failure
from dnd5e_engine.evaluation_projection import EvaluationInvariantError, attack_delta
from dnd5e_engine.evaluation_saves import save_actor_failure
from dnd5e_engine.evaluation_state import CombatSnapshot
from dnd5e_engine.events import EffectExpiryReason


def _identity(effect: EffectState) -> EffectIdentity:
    """Return the complete identity of one typed effect."""
    return (effect.target_id, effect.id, effect.origin)


def hold_poison_pair(snapshot: CombatSnapshot) -> tuple[EffectIdentity, EffectIdentity] | None:
    """Identify the exact two bound source kinds without admitting their graph yet."""
    if len(snapshot.effect_states) != 2 or len(snapshot.combat_state.concentration_chain) != 1:
        return None
    hold = next(
        (
            effect
            for effect in snapshot.effect_states
            if effect.lifecycle is not None and effect.lifecycle.source_slug == "hold-person"
        ),
        None,
    )
    poison = next(
        (
            effect
            for effect in snapshot.effect_states
            if effect.lifecycle is not None and effect.lifecycle.source_slug == "cunning-strike"
        ),
        None,
    )
    if hold is None or poison is None or hold.target_id != poison.target_id:
        return None
    return _identity(hold), _identity(poison)


def _single_view(
    snapshot: CombatSnapshot, keep: EffectIdentity, drop: EffectIdentity, *, hold: bool
) -> CombatSnapshot:
    """Expose one exact graph to its existing conservative admission/projector."""
    state = snapshot.combat_state
    effects = tuple(e for e in snapshot.effect_states if _identity(e) == keep)
    actors = tuple(
        actor.model_copy(
            update={
                "conditions": [
                    c
                    for c in actor.conditions
                    if not (actor.entity_id == drop[0] and c.source_effect_id == drop[1])
                ],
                **(
                    {"concentration_effect_id": None}
                    if not hold and actor.entity_id in state.concentration_chain
                    else {}
                ),
            }
        )
        for actor in snapshot.character_states
    )
    return snapshot.model_copy(
        update={
            "effect_states": effects,
            "character_states": actors,
            "combat_state": state.model_copy(
                update={
                    "effect_lifecycles": tuple(
                        r for r in state.effect_lifecycles if r.identity == keep
                    ),
                    "conditions_by_effect": tuple(
                        r for r in state.conditions_by_effect if r.identity == keep
                    ),
                    **(
                        {}
                        if hold
                        else {"concentration_chain": {}, "concentration_rounds_remaining": {}}
                    ),
                }
            ),
        }
    )


def hold_poison_support_failure(snapshot: CombatSnapshot, loader: AssetLoader) -> str | None:
    """Require two complete, independent canonical graphs on one living target."""
    pair = hold_poison_pair(snapshot)
    if pair is None:
        return "exactly one same-target Hold Person and Poison pair is required"
    hold, poison = pair
    if (
        len(snapshot.combat_state.effect_lifecycles) != 2
        or len(snapshot.combat_state.conditions_by_effect) != 2
    ):
        return "paired effects require exactly two complete clocks and lineages"
    if {r.identity for r in snapshot.combat_state.effect_lifecycles} != set(pair) or {
        r.identity for r in snapshot.combat_state.conditions_by_effect
    } != set(pair):
        return "paired effect clock or lineage identity differs from the effect list"
    actor = next((a for a in snapshot.character_states if a.entity_id == hold[0]), None)
    if actor is None or {c.source_effect_id for c in actor.conditions} != {hold[1], poison[1]}:
        return "paired target requires exactly its two linked conditions"
    if len(actor.conditions) != 2:
        return "paired target has unrelated or duplicate conditions"
    hold_view = _single_view(snapshot, hold, poison, hold=True)
    poison_view = _single_view(snapshot, poison, hold, hold=False)
    poison_effect = poison_view.effect_states[0]
    poison_actor = next(a for a in poison_view.character_states if a.entity_id == poison[0])
    app = poison_effect.lifecycle
    assert app is not None
    if app.source_id not in {a.entity_id for a in snapshot.character_states}:
        return "Poison source must be an explicit encounter actor"
    if any(not a.is_alive or a.hp_current <= 0 for a in snapshot.character_states):
        return "paired effect turn excludes dying or dead actors"
    # Hold's complete encounter admission reviews every actor's identity, resources,
    # equipment and save facts. The second save consumes only this target's Poison
    # definition, expiry clock and condition after its Hold condition is removed.
    return (
        hold_turn_support_failure(hold_view, loader)
        or _definition_failure(poison_effect, loader)
        or _clock_failure(poison_view, poison_effect)
        or _poison_condition_failure(poison_effect, poison_actor)
        or save_actor_failure(
            poison_actor, loader, reviewed_identity=True, reviewed_concentration=True
        )
    )


class HoldPoisonTurnComputation(HoldTurnComputation):
    """Use Hold's ordered TurnEnd dispatcher while expiring Poison independently."""

    def __init__(self, snapshot: CombatSnapshot, rng: Random) -> None:
        super().__init__(snapshot, rng)
        pair = hold_poison_pair(snapshot)
        assert pair is not None
        self.poison_identity = pair[1]

    def expire_linked_effect(self, identity: EffectIdentity, reason: EffectExpiryReason) -> None:
        """Keep Poison outside the concentration chain on its own expiry."""
        if identity == self.poison_identity:
            if reason not in ("duration", "save_succeeded"):
                raise EvaluationInvariantError("Poison expiry has an unrelated cause")
            EffectTurnComputation.expire_effect(cast(EffectTurnComputation, self), identity, reason)
        else:
            super().expire_linked_effect(identity, reason)


def hold_poison_delta(before: CombatSnapshot, after: CombatSnapshot) -> StateDelta:
    """Combine the two exact single-profile graph deltas with one mechanical delta."""
    pair = hold_poison_pair(before)
    assert pair is not None
    hold, poison = pair
    hold_delta = concentration_delta(
        _single_view(before, hold, poison, hold=True),
        _single_view(after, hold, poison, hold=True),
    )
    poison_delta = effect_turn_delta(
        _single_view(before, poison, hold, hold=False),
        _single_view(after, poison, hold, hold=False),
    )
    original = before.combat_state
    normalized = after.model_copy(
        update={
            "effect_states": before.effect_states,
            "character_states": tuple(
                actor.model_copy(update={"concentration_effect_id": old.concentration_effect_id})
                for old, actor in zip(before.character_states, after.character_states, strict=True)
            ),
            "combat_state": after.combat_state.model_copy(
                update={
                    "effect_lifecycles": original.effect_lifecycles,
                    "conditions_by_effect": original.conditions_by_effect,
                    "concentration_chain": original.concentration_chain,
                    "concentration_rounds_remaining": original.concentration_rounds_remaining,
                }
            ),
        }
    )
    base = attack_delta(before, normalized)
    graph = tuple(
        op
        for delta in (hold_delta, poison_delta)
        for op in delta.operations
        if isinstance(op, (EffectLifecycleUpdate, ConcentrationUpdate))
    )
    updates = {op.identity: op for op in graph if isinstance(op, EffectLifecycleUpdate)}
    if len(updates) != len([op for op in graph if isinstance(op, EffectLifecycleUpdate)]):
        raise EvaluationInvariantError("duplicate paired effect transition")
    ordered = tuple(
        updates[_identity(effect)]
        for effect in before.effect_states
        if _identity(effect) in updates
    )
    concentration = tuple(op for op in graph if isinstance(op, ConcentrationUpdate))
    return StateDelta(
        expected_world_version=before.world_version,
        operations=(*base.operations, *ordered, *concentration),
    )
