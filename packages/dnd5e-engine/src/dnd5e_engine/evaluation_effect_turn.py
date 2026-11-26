"""One reviewed, already-authorized Poison lifecycle; no creation or live hooks."""

from collections.abc import Callable
from dataclasses import replace
from functools import partial
from random import Random
from typing import Literal, Protocol, cast

from dnd5e_srd_data.loader import AssetLoader
from dnd5e_srd_data.schema.lifecycle import EffectLifecycleSpec

from dnd5e_engine.activities.effects import bind_effect_lifecycle, passive_effect_to_active_effect
from dnd5e_engine.effect_lifecycle import (
    EffectIdentity,
    OngoingEffectLifecycle,
    conditions_after_effect_expiry,
)
from dnd5e_engine.evaluation_actor import actor_state
from dnd5e_engine.evaluation_computation import CombatComputation
from dnd5e_engine.evaluation_concentration import concentration_identity_failure
from dnd5e_engine.evaluation_contracts import SavePayload
from dnd5e_engine.evaluation_delta import EffectLifecycleUpdate, StateDelta
from dnd5e_engine.evaluation_effects import EffectState, effect_state
from dnd5e_engine.evaluation_preflight import snapshot_support_failure, template_support_failure
from dnd5e_engine.evaluation_projection import EvaluationInvariantError, attack_delta
from dnd5e_engine.evaluation_ruleset import _canonical
from dnd5e_engine.evaluation_saves import resolve_snapshot_save, save_actor_failure
from dnd5e_engine.evaluation_state import CharacterStateV2, CombatSnapshot, LifecycleRecord
from dnd5e_engine.events import (
    CombatEvent,
    ConditionRemoved,
    ConditionType,
    EffectExpired,
    TurnPhase,
)

POISON_FEATURE = "cunning-strike"
POISON_ACTIVITY = "n64fvJMT9fPUy7DH"


class _EffectListOwner(Protocol):
    """Expose the live candidate list shared by both supported turn computations."""

    effects: list[EffectState]


def _definition_failure(effect: EffectState, loader: AssetLoader) -> str | None:
    """Return the reason an effect definition is outside the reviewed turn profile."""
    app = effect.lifecycle
    if app is None or (
        app.source_kind != "feature"
        or app.source_slug != POISON_FEATURE
        or app.activity_id != POISON_ACTIVITY
        or app.save_ability != "con"
        or app.save_dc is None
        or app.save_dc < 0
        or app.is_magical
    ):
        return "only captured nonmagical Cunning Strike Poison is migrated"
    feature = loader.get_feature(POISON_FEATURE)
    rider = feature.attack_riders.get(POISON_ACTIVITY) if feature else None
    if feature is None or rider is None or len(rider.effects) != 1:
        return "pinned Poison declaration is absent or ambiguous"
    binding = rider.effects[0]
    spec = binding.lifecycle
    if spec is None or spec.repeat_save is None or spec.maximum_rounds is None:
        return "pinned Poison repeat/expiry declaration is incomplete"
    # Admit the reviewed repeat/cap profile only, never child/damage/one-use mechanics.
    basic = EffectLifecycleSpec(repeat_save=spec.repeat_save, maximum_rounds=spec.maximum_rounds)
    if spec != basic or binding.expiry != "none":
        return "additional effect lifecycle mechanics are not migrated"
    definitions = [p for p in feature.passive_effects if p.id == binding.effect_id]
    if len(definitions) != 1:
        return "pinned Poison effect identity is absent or ambiguous"
    expected = bind_effect_lifecycle(
        passive_effect_to_active_effect(
            definitions[0], target_id=effect.target_id, caster_id=app.source_id
        ),
        spec,
        source_id=app.source_id,
        source_kind="feature",
        source_slug=POISON_FEATURE,
        activity_id=POISON_ACTIVITY,
        save_ability="con",
        save_dc=app.save_dc,
        is_magical=False,
    )
    if effect != effect_state(expected) or effect.statuses != {"poisoned"}:
        return "effect facts differ from the complete pinned Poison definition"
    if (
        effect.disabled
        or effect.transfer
        or effect.changes
        or effect.action_policy
        or effect.end_effects
    ):
        return "suppressed, transferred, numeric or child effects are not migrated"
    return None


def _clock_failure(snapshot: CombatSnapshot, effect: EffectState) -> str | None:
    """Return the reason an effect clock cannot be represented by the admitted profile."""
    state = snapshot.combat_state
    if len(state.effect_lifecycles) != 1 or len(state.conditions_by_effect) != 1:
        return "exactly one lifecycle and condition lineage record is required"
    record, link = state.effect_lifecycles[0], state.conditions_by_effect[0]
    identity = (effect.target_id, effect.id, effect.origin)
    clock = record.state
    app = effect.lifecycle
    assert app is not None
    if (
        record.identity != identity
        or clock.identity != identity
        or link.identity != identity
        or link.statuses != ["poisoned"]
        or _canonical(clock.application) != _canonical(app)
    ):
        return "full effect identity, application or lineage mismatch"
    if not (
        1 <= clock.applied_turn_serial <= state.turn_serial
        and 1 <= clock.applied_round <= state.round_number
    ):
        return "effect application clock is outside the supplied combat history"
    last = clock.last_repeat_turn_serial
    if last is not None and not clock.applied_turn_serial <= last <= state.turn_serial:
        return "repeat clock is outside the supplied combat history"
    expected = OngoingEffectLifecycle.from_application(
        identity, clock.application, clock.applied_turn_serial, clock.applied_round
    )
    if clock != replace(expected, last_repeat_turn_serial=last):
        return "effect expiry clock contradicts its captured declaration"
    return None


def _poison_condition_failure(effect: EffectState, actor: CharacterStateV2) -> str | None:
    """Check the exact captured Poison attachment on its save target."""
    if len(actor.conditions) != 1:
        return "exactly one linked Poison condition is required"
    condition = actor.conditions[0]
    if (
        condition.condition != "poisoned"
        or condition.source_effect_id != effect.id
        or condition.source_entity_id != "implied:effect"
        or condition.scope != "combat"
        or condition.duration_rounds is not None
        or condition.save_dc is not None
        or condition.applied_round != 0
        or condition.exhaustion_level != 1
        or "poisoned" in actor.condition_immunities
    ):
        return "Poison condition provenance differs from the captured attachment"
    return None


def effect_turn_support_failure(snapshot: CombatSnapshot, loader: AssetLoader) -> str | None:
    """Check effect/clock dependencies before candidate turn resolution."""
    if len(snapshot.effect_states) != 1:
        return "only one reviewed ongoing effect is migrated"
    effect = snapshot.effect_states[0]
    failure = _definition_failure(effect, loader) or _clock_failure(snapshot, effect)
    if failure:
        return failure
    assert effect.lifecycle is not None
    actors = {a.entity_id: a for a in snapshot.character_states}
    if effect.target_id not in actors or effect.lifecycle.source_id not in actors:
        return "effect source and target must be explicit actors"
    plain = snapshot.model_copy(
        update={
            "effect_states": (),
            "character_states": tuple(
                a.model_copy(update={"conditions": []}) for a in actors.values()
            ),
            "combat_state": snapshot.combat_state.model_copy(
                update={
                    "effect_lifecycles": (),
                    "conditions_by_effect": (),
                }
            ),
        }
    )
    class_identity_failure = partial(
        concentration_identity_failure, snapshot=plain, loader=loader, composed=True
    )
    for actor in actors.values():
        if not actor.is_alive or actor.hp_current <= 0:
            return "effect turn excludes dying/dead and concentration cleanup branches"
        expected_conditions = actor.conditions
        if actor.entity_id == effect.target_id:
            if failure := _poison_condition_failure(effect, actor):
                return failure
        elif expected_conditions:
            return "other conditions are not admitted in this effect slice"
    # Remove only the completely validated slice to reuse existing conservative gates.
    legacy_failure = next(
        (
            failure
            for actor in actors.values()
            if (failure := save_actor_failure(actor, loader)) is not None
        ),
        None,
    ) or snapshot_support_failure(plain, turn_lifecycle=True, movement=True)
    if legacy_failure is None:
        return template_support_failure(plain, loader)
    if not any(actor.classes or actor.class_slug for actor in actors.values()):
        return legacy_failure

    def reviewed_identity(actor: CharacterStateV2) -> str | None:
        """Review complete class profiles while retaining old classless gates."""
        if actor.classes or actor.class_slug:
            return class_identity_failure(actor)
        if actor.weapon_mastery_slugs:
            return "trained weapon mastery execution is not migrated"
        return None

    for actor in actors.values():
        failure = reviewed_identity(actor) or save_actor_failure(
            actor,
            loader,
            reviewed_identity=bool(actor.classes or actor.class_slug),
        )
        if failure:
            return failure
    return snapshot_support_failure(
        plain, turn_lifecycle=True, movement=True, actor_dependencies=reviewed_identity
    ) or template_support_failure(plain, loader)


def run_snapshot_effect_boundary(
    computation: CombatComputation,
    actor_id: str,
    expire: Callable[[EffectIdentity, Literal["duration", "save_succeeded"]], None],
) -> None:
    """Settle reviewed effects in the fixed snapshot's authority-list order.

    Each repeat or expiry changes only this candidate before the next entry.
    A source's repeat precedes its own expiry, per its captured rule. The
    Poison and Hold Person callers validate their effect graphs up front.
    """
    if actor_id in computation.state.dead_ids:
        return
    for effect in computation.snapshot.effect_states:
        identity = (effect.target_id, effect.id, effect.origin)
        if not any(
            (current.target_id, current.id, current.origin) == identity
            for current in cast(_EffectListOwner, computation).effects
        ):
            continue
        record = next(
            (
                record
                for record in computation.state.effect_lifecycles
                if record.identity == identity
            ),
            None,
        )
        if record is None:
            continue
        clock = record.state
        if clock.repeats_at(actor_id, computation.state.turn_serial):
            clock = clock.repeated(computation.state.turn_serial)
            computation.state = computation.state.model_copy(
                update={
                    "effect_lifecycles": tuple(
                        LifecycleRecord(identity=clock.identity, state=clock)
                        if r.identity == clock.identity
                        else r
                        for r in computation.state.effect_lifecycles
                    )
                }
            )
            app = clock.application
            assert app.save_ability is not None
            assert app.save_dc is not None
            original = next(
                a for a in computation.snapshot.character_states if a.entity_id == actor_id
            )
            event = resolve_snapshot_save(
                actor_state(computation.actors[actor_id], original),
                SavePayload(
                    kind="rules.save",
                    target_id=actor_id,
                    ability=app.save_ability,
                    dc=app.save_dc,
                    advantage=(),
                    disadvantage=(),
                    is_magical=app.is_magical,
                ),
                computation.rng,
            )
            computation.emit(event)
            if event.succeeded:
                expire(clock.identity, "save_succeeded")
        if any(
            r.identity == identity for r in computation.state.effect_lifecycles
        ) and clock.expires_at(
            actor_id, "end", computation.state.turn_serial, computation.state.round_number
        ):
            expire(clock.identity, "duration")


class EffectTurnComputation(CombatComputation):
    """Per-call selected effect record; all other turn calculations are R11's core."""

    def __init__(self, snapshot: CombatSnapshot, rng: Random) -> None:
        """Keep the fixed input and an isolated working effect list."""
        super().__init__(snapshot, rng)
        self.effects = list(snapshot.effect_states)

    def emit(self, event: CombatEvent) -> None:
        """Append mechanical event evidence and fold its consequences into this candidate
        computation.
        """
        super().emit(event)
        if isinstance(event, TurnPhase) and event.phase == "turn_end":
            assert event.actor_id is not None
            self.effect_boundary(event.actor_id)

    def effect_boundary(self, actor_id: str) -> None:
        """Process the effect lifecycle boundary in the isolated candidate."""
        run_snapshot_effect_boundary(self, actor_id, self.expire_effect)

    def expire_effect(
        self, identity: EffectIdentity, reason: Literal["duration", "save_succeeded"]
    ) -> None:
        """Remove one complete identity while retaining later candidate sources."""
        effect = next(e for e in self.effects if (e.target_id, e.id, e.origin) == identity)
        link = next(r for r in self.state.conditions_by_effect if r.identity == identity)
        self.effects.remove(effect)
        self.events.append(
            EffectExpired(
                target_id=effect.target_id,
                effect_id=effect.id,
                origin=effect.origin,
                reason=reason,
            )
        )
        actor = self.actors[effect.target_id]
        shared = {
            status
            for other in self.state.conditions_by_effect
            if other.identity != identity
            and other.identity[0] == effect.target_id
            and other.identity[1] == effect.id
            for status in other.statuses
        }
        remaining = conditions_after_effect_expiry(
            actor.conditions, effect.id, link.statuses, shared
        )
        self.actors[effect.target_id] = actor.model_copy(update={"conditions": remaining})
        self.state = self.state.model_copy(
            update={
                "effect_lifecycles": tuple(
                    r for r in self.state.effect_lifecycles if r.identity != identity
                ),
                "conditions_by_effect": tuple(
                    r for r in self.state.conditions_by_effect if r.identity != identity
                ),
            }
        )
        for status in link.statuses:
            if not any(c.condition == status for c in remaining):
                self.emit(
                    ConditionRemoved(
                        target_id=effect.target_id, condition=cast(ConditionType, status)
                    )
                )

    def candidate_state(self) -> CombatSnapshot:
        """Project this computation's working actors and components into a new candidate
        snapshot.
        """
        return (
            super()
            .candidate_state()
            .model_copy(
                update={
                    "effect_states": tuple(self.effects),
                }
            )
        )


def effect_turn_delta(before: CombatSnapshot, after: CombatSnapshot) -> StateDelta:
    """Project effect turn changes into guarded, uncommitted Delta operations."""
    old, new = before.combat_state, after.combat_state
    normalized = after.model_copy(
        update={
            "effect_states": before.effect_states,
            "combat_state": new.model_copy(
                update={
                    "effect_lifecycles": old.effect_lifecycles,
                    "conditions_by_effect": old.conditions_by_effect,
                }
            ),
        }
    )
    base = attack_delta(before, normalized)
    if (
        before.effect_states == after.effect_states
        and old.effect_lifecycles == new.effect_lifecycles
        and old.conditions_by_effect == new.conditions_by_effect
    ):
        return base
    if len(before.effect_states) != 1 or len(after.effect_states) > 1:
        raise EvaluationInvariantError("effect projector requires its admitted single effect")
    effect = before.effect_states[0]
    operation = EffectLifecycleUpdate(
        kind="combat.effect_lifecycle_update",
        combat_id=old.combat_id,
        identity=(effect.target_id, effect.id, effect.origin),
        expected_effect=effect,
        effect=after.effect_states[0] if after.effect_states else None,
        expected_lifecycle=old.effect_lifecycles[0],
        lifecycle=new.effect_lifecycles[0] if new.effect_lifecycles else None,
        expected_lineage=old.conditions_by_effect[0],
        lineage=new.conditions_by_effect[0] if new.conditions_by_effect else None,
    )
    return base.model_copy(update={"operations": (*base.operations, operation)})
