"""Compose independently validated Hold Person and Poison graphs at TurnEnd."""

from __future__ import annotations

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
    _identity,
    _poison_graph_failure,
    effect_turn_delta,
    is_poison_turn_effect,
)
from dnd5e_engine.evaluation_hold_turn import HoldTurnComputation, hold_turn_support_failure
from dnd5e_engine.evaluation_projection import EvaluationInvariantError, attack_delta
from dnd5e_engine.evaluation_saves import save_actor_failure
from dnd5e_engine.evaluation_state import CombatSnapshot
from dnd5e_engine.events import EffectExpiryReason


def hold_poison_source(snapshot: CombatSnapshot) -> str | None:
    """Identify a mixed roster for admission through the native Hold source profile."""
    chain = snapshot.combat_state.concentration_chain
    if len(chain) != 1 or not any(is_poison_turn_effect(e) for e in snapshot.effect_states):
        return None
    return next(iter(chain))


def _profile_view(snapshot: CombatSnapshot, *, poison: bool) -> CombatSnapshot:
    """Expose a whole source profile while preserving its original actor and clock facts."""
    state = snapshot.combat_state
    poison_effects = tuple(e for e in snapshot.effect_states if is_poison_turn_effect(e))
    poison_ids = {_identity(effect) for effect in poison_effects}
    poison_conditions = {(effect.target_id, effect.id) for effect in poison_effects}
    actors = tuple(
        actor.model_copy(
            update={
                "conditions": [
                    condition
                    for condition in actor.conditions
                    if ((actor.entity_id, condition.source_effect_id) in poison_conditions)
                    == poison
                ],
                **(
                    {"concentration_effect_id": None}
                    if poison and actor.entity_id in state.concentration_chain
                    else {}
                ),
            }
        )
        for actor in snapshot.character_states
    )
    return snapshot.model_copy(
        update={
            "effect_states": tuple(
                effect
                for effect in snapshot.effect_states
                if (_identity(effect) in poison_ids) == poison
            ),
            "character_states": actors,
            "combat_state": state.model_copy(
                update={
                    "effect_lifecycles": tuple(
                        record
                        for record in state.effect_lifecycles
                        if (record.identity in poison_ids) == poison
                    ),
                    "conditions_by_effect": tuple(
                        record
                        for record in state.conditions_by_effect
                        if (record.identity in poison_ids) == poison
                    ),
                    **(
                        {"concentration_chain": {}, "concentration_rounds_remaining": {}}
                        if poison
                        else {}
                    ),
                }
            ),
        }
    )


def hold_poison_support_failure(snapshot: CombatSnapshot, loader: AssetLoader) -> str | None:
    """Fail closed unless both native rule profiles have complete independent graphs."""
    if hold_poison_source(snapshot) is None:
        return "mixed effects require the native Hold concentration source and captured Poison"
    hold_view = _profile_view(snapshot, poison=False)
    poison_view = _profile_view(snapshot, poison=True)
    if failure := hold_turn_support_failure(hold_view, loader) or _poison_graph_failure(
        poison_view, loader
    ):
        return failure
    # The Hold profile checked every actor's identity and other dependencies. Also
    # check every Poison target's actual conditions against the compiled save rules.
    targets = {effect.target_id for effect in poison_view.effect_states}
    for actor in snapshot.character_states:
        if actor.entity_id in targets and (
            failure := save_actor_failure(
                actor, loader, reviewed_identity=True, reviewed_concentration=True
            )
        ):
            return failure
    return None


class HoldPoisonTurnComputation(HoldTurnComputation):
    """Use Hold's ordered TurnEnd dispatcher while expiring independent Poison effects."""

    def expire_linked_effect(self, identity: EffectIdentity, reason: EffectExpiryReason) -> None:
        """Apply the expiry rule for the current effect's actual source profile."""
        effect = next(effect for effect in self.effects if _identity(effect) == identity)
        if is_poison_turn_effect(effect):
            if reason not in ("duration", "save_succeeded"):
                raise EvaluationInvariantError("Poison expiry has an unrelated cause")
            EffectTurnComputation.expire_effect(cast(EffectTurnComputation, self), identity, reason)
        else:
            super().expire_linked_effect(identity, reason)


def hold_poison_delta(before: CombatSnapshot, after: CombatSnapshot) -> StateDelta:
    """Combine guarded source transitions in the original authority order."""
    hold_delta = concentration_delta(
        _profile_view(before, poison=False),
        _profile_view(after, poison=False),
    )
    poison_delta = effect_turn_delta(
        _profile_view(before, poison=True),
        _profile_view(after, poison=True),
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
        raise EvaluationInvariantError("duplicate effect transition")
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
