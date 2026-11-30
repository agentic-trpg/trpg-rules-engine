"""Validate, resolve and project the reviewed Cunning Strike Poison turn graph."""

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
    effect_identity,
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
from dnd5e_engine.evaluation_state import (
    CharacterStateV2,
    CombatSnapshot,
    CombatState,
    ConditionLink,
    ConditionRecord,
    LifecycleRecord,
)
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


def _identity(effect: EffectState) -> EffectIdentity:
    """Return the complete identity of a captured effect."""
    return effect_identity(effect)


def is_poison_turn_effect(effect: EffectState) -> bool:
    """Recognize the captured Poison activity before validating its definition."""
    app = effect.lifecycle
    return (
        app is not None
        and app.source_kind == "feature"
        and app.source_slug == POISON_FEATURE
        and app.activity_id == POISON_ACTIVITY
    )


def _definition_failure(effect: EffectState, loader: AssetLoader) -> str | None:
    """Return the reason an effect definition is outside the reviewed turn profile."""
    app = effect.lifecycle
    if app is None or (
        not is_poison_turn_effect(effect)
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
    expected = expected.model_copy(update={"effect_instance_id": effect.effect_instance_id})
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


def _clock_failure(
    state: CombatState, effect: EffectState, record: LifecycleRecord, link: ConditionLink
) -> str | None:
    """Check one full effect identity and its captured combat clock and lineage."""
    identity = _identity(effect)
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


def _poison_condition_failure(actor: CharacterStateV2, condition: ConditionRecord) -> str | None:
    """Check the captured provenance of an implied Poison attachment."""
    if (
        condition.condition != "poisoned"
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


def _poison_graph_failure(snapshot: CombatSnapshot, loader: AssetLoader) -> str | None:
    """Check canonical Poison effects, full clocks and shared condition attachments."""
    state = snapshot.combat_state
    effects = snapshot.effect_states
    identities = {_identity(effect) for effect in effects}
    clocks = {record.identity: record for record in state.effect_lifecycles}
    links = {link.identity: link for link in state.conditions_by_effect}
    if (
        not effects
        or len(identities) != len(effects)
        or set(clocks) != identities
        or len(clocks) != len(state.effect_lifecycles)
        or set(links) != identities
        or len(links) != len(state.conditions_by_effect)
    ):
        return "Poison requires complete, unique clocks and lineages for the exact effect roster"
    actors = {actor.entity_id: actor for actor in snapshot.character_states}
    attachments: dict[str, set[str]] = {}
    for effect in effects:
        identity = _identity(effect)
        if failure := _definition_failure(effect, loader) or _clock_failure(
            state, effect, clocks[identity], links[identity]
        ):
            return failure
        assert effect.lifecycle is not None
        if effect.target_id not in actors or effect.lifecycle.source_id not in actors:
            return "effect source and target must be explicit actors"
        attachments.setdefault(effect.target_id, set()).add(effect.id)
    for actor in actors.values():
        if not actor.is_alive or actor.hp_current <= 0:
            return "effect turn excludes dying/dead and concentration cleanup branches"
        expected = attachments.get(actor.entity_id, set())
        attached = {condition.source_effect_id for condition in actor.conditions}
        # Origins sharing an effect ID share its implied condition on this target.
        if attached != expected or len(actor.conditions) != len(expected):
            return "Poison condition attachments differ from the exact effect roster"
        for condition in actor.conditions:
            if failure := _poison_condition_failure(actor, condition):
                return failure
    return None


def effect_turn_support_failure(snapshot: CombatSnapshot, loader: AssetLoader) -> str | None:
    """Check the Poison graph and its encounter dependencies before turn resolution."""
    if failure := _poison_graph_failure(snapshot, loader):
        return failure
    actors = {a.entity_id: a for a in snapshot.character_states}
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
    """Settle the candidate's effects in authority-list order at this TurnEnd.

    Effects attached at earlier phases enter this boundary in their application order.
    Each repeat or expiry changes the candidate before the next entry. A source's
    repeat precedes its own expiry, per its captured rule.
    """
    if actor_id in computation.state.dead_ids:
        return
    owner = cast(_EffectListOwner, computation)
    for effect in tuple(owner.effects):
        identity = effect_identity(effect)
        if not any(effect_identity(current) == identity for current in owner.effects):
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
    """Resolve the admitted effect roster through the ordinary turn computation."""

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

    def end_death_anchored_effects(self, actor_id: str) -> None:
        """End exact Turn deadlines immediately in the admitted graph's effect order."""
        anchored = {
            record.identity
            for record in self.state.effect_lifecycles
            if record.state.expires_at_anchor_death(actor_id)
        }
        for effect in tuple(self.effects):
            if (identity := effect_identity(effect)) in anchored:
                self.expire_effect(identity, "source_dead")

    def expire_effect(
        self,
        identity: EffectIdentity,
        reason: Literal["duration", "save_succeeded", "source_dead"],
    ) -> None:
        """Remove one complete identity while retaining later candidate sources."""
        effect = next(e for e in self.effects if effect_identity(e) == identity)
        link = next(r for r in self.state.conditions_by_effect if r.identity == identity)
        self.effects.remove(effect)
        self.events.append(
            EffectExpired(
                target_id=effect.target_id,
                effect_id=effect.id,
                origin=effect.origin,
                reason=reason,
                effect_instance_id=effect.effect_instance_id,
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
    active = {_identity(effect): effect for effect in after.effect_states}
    old_clocks = {record.identity: record for record in old.effect_lifecycles}
    new_clocks = {record.identity: record for record in new.effect_lifecycles}
    old_links = {link.identity: link for link in old.conditions_by_effect}
    new_links = {link.identity: link for link in new.conditions_by_effect}
    original = {_identity(effect) for effect in before.effect_states}
    if (
        len(original) != len(before.effect_states)
        or original != set(old_clocks)
        or len(old_clocks) != len(old.effect_lifecycles)
        or original != set(old_links)
        or len(old_links) != len(old.conditions_by_effect)
        or not set(active) <= original
        or len(active) != len(after.effect_states)
        or set(active) != set(new_clocks)
        or len(new_clocks) != len(new.effect_lifecycles)
        or set(active) != set(new_links)
        or len(new_links) != len(new.conditions_by_effect)
    ):
        raise EvaluationInvariantError("incomplete effect turn graph transition")
    operations = list(base.operations)
    for effect in before.effect_states:
        identity = _identity(effect)
        current = active.get(identity)
        clock = new_clocks.get(identity)
        link = new_links.get(identity)
        if (current, clock, link) == (effect, old_clocks[identity], old_links[identity]):
            continue
        operations.append(
            EffectLifecycleUpdate(
                kind="combat.effect_lifecycle_update",
                combat_id=old.combat_id,
                identity=identity,
                expected_effect=effect,
                effect=current,
                expected_lifecycle=old_clocks[identity],
                lifecycle=clock,
                expected_lineage=old_links[identity],
                lineage=link,
            )
        )
    return base.model_copy(update={"operations": tuple(operations)})
