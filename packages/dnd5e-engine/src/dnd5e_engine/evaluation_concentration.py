"""Evaluate Concentration consequences of completed damage from fixed inputs.

Combat folds existing supported effect groups through the completed instance hook.
The separate concentration check returns a decision and RNG evidence to the host, which
owns the damage source and the full lifecycle and membership of the active group.
"""

import random
from copy import deepcopy
from dataclasses import replace
from functools import partial
from typing import Annotated, Literal, TypedDict, cast

from dnd5e_srd_data.loader import AssetLoader
from dnd5e_srd_data.schema.common import SaveActivity
from dnd5e_srd_data.schema.spell import Spell
from pydantic import Field

from dnd5e_engine.activities.context import DamageInstanceContext
from dnd5e_engine.activities.effects import bind_effect_lifecycle, passive_effect_to_active_effect
from dnd5e_engine.activities.save_primitive import SaveRoll
from dnd5e_engine.concentration_rules import concentration_anchor, roll_damage_concentration
from dnd5e_engine.damage_rules import concentration_dc
from dnd5e_engine.effect_lifecycle import (
    EffectIdentity,
    OngoingEffectLifecycle,
    concentration_chain_after_expiry,
    conditions_after_effect_expiry,
    effect_identity,
)
from dnd5e_engine.evaluation_actor import actor_state
from dnd5e_engine.evaluation_base import EvaluationModel
from dnd5e_engine.evaluation_computation import CombatComputation
from dnd5e_engine.evaluation_contracts import (
    EvaluationVersion,
    ReadVersion,
    RuleError,
    RuleEvaluationResult,
    SavePayload,
)
from dnd5e_engine.evaluation_delta import ConcentrationUpdate, EffectLifecycleUpdate, StateDelta
from dnd5e_engine.evaluation_dependencies import (
    concentration_save_identity_failure,
    damage_save_identity_failure,
)
from dnd5e_engine.evaluation_effects import EffectState, effect_state
from dnd5e_engine.evaluation_preflight import snapshot_support_failure
from dnd5e_engine.evaluation_projection import EvaluationInvariantError, attack_delta
from dnd5e_engine.evaluation_rng import RNGContext, RNGTransition
from dnd5e_engine.evaluation_ruleset import (
    RulesetBinding,
    _canonical,
    get_default_ruleset,
    verify_ruleset,
)
from dnd5e_engine.evaluation_saves import (
    roll_snapshot_save,
    save_actor_failure,
    save_condition_failure,
)
from dnd5e_engine.evaluation_stages import EventStageFacts
from dnd5e_engine.evaluation_state import CharacterStateV2, CombatSnapshot, CombatState
from dnd5e_engine.events import (
    CombatEvent,
    ConcentrationCheck,
    ConcentrationDropped,
    ConditionApplied,
    ConditionRemoved,
    ConditionType,
    DamageApplied,
    DamageType,
    Death,
    EffectExpired,
    EffectExpiryReason,
)
from dnd5e_engine.rules.conditions import Condition, conditions_break_concentration


class ConcentrationDamageCheckRequest(EvaluationModel):
    """Check one completed post-defense damage packet for an active concentrator.

    The host supplies the target's settled condition and HP facts, verifies active group
    membership and absence of unsupported effect modifiers, and correlates the packet
    with its damage evidence. Amount includes damage absorbed by temporary HP.
    """

    target: CharacterStateV2
    amount: Annotated[int, Field(ge=0)]
    damage_instance_id: Annotated[str, Field(min_length=1)]
    ruleset_binding: RulesetBinding
    rng_context: RNGContext


class ConcentrationDamageCheckResult(EvaluationModel):
    """Carry an uncommitted Concentration decision and any Concentration Saving Throw evidence."""

    target_id: Annotated[str, Field(min_length=1)]
    damage_instance_id: Annotated[str, Field(min_length=1)]
    damage_amount: Annotated[int, Field(ge=0)]
    input_ruleset_binding: RulesetBinding
    outcome: Literal["retained", "broken", "ended", "unsupported"]
    check: ConcentrationCheck | None
    rng_transition: RNGTransition | None
    error: RuleError | None

    def verify_request(self, request: ConcentrationDamageCheckRequest) -> None:
        """Verify packet correlation and consistency of the decision, event and RNG fence."""
        if (
            self.target_id != request.target.entity_id
            or self.damage_instance_id != request.damage_instance_id
            or self.damage_amount != request.amount
            or self.input_ruleset_binding != request.ruleset_binding
        ):
            raise ValueError("concentration check does not match its request")
        check, transition = self.check, self.rng_transition
        if self.outcome == "unsupported":
            if self.error is None or check is not None or transition is not None:
                raise ValueError("unsupported concentration check carries rule consequences")
            return
        if self.error is not None or transition is None:
            raise ValueError("concentration decision lacks its RNG transition")
        transition.verify_input(request.rng_context)
        ended = _ends_concentration(request.target)
        if not ended and request.target.hp_current <= 0:
            raise ValueError("concentration decision lacks settled zero-HP lifecycle facts")
        if ended or request.amount == 0:
            expected = "ended" if ended else "retained"
            if self.outcome != expected or check is not None or transition.state_changed:
                raise ValueError("automatic concentration decision carries inconsistent evidence")
        elif (
            check is None
            or not transition.state_changed
            or check.target_id != self.target_id
            or check.dc != concentration_dc(request.amount)
            or check.natural is None
            or not 1 <= check.natural <= 20
            or check.modifier is None
            or check.roll_total != check.natural + check.modifier
            or check.succeeded != (check.roll_total >= check.dc)
            or self.outcome != ("retained" if check.succeeded else "broken")
        ):
            raise ValueError("concentration save evidence contradicts the damage decision")


def _ends_concentration(target: CharacterStateV2) -> bool:
    """Return whether settled death or condition facts end concentration without a roll."""
    return not target.is_alive or conditions_break_concentration(
        [c.condition for c in target.conditions]
    )


def _snapshot_concentration_check(
    target: CharacterStateV2, amount: int, rng: random.Random
) -> ConcentrationCheck:
    """Use the shared concentration rule with an admitted fixed-actor save profile."""

    def constitution_save(dc: int) -> SaveRoll:
        """Roll the target's Constitution save without cover, magic or explicit flags."""
        return roll_snapshot_save(
            target,
            SavePayload(
                kind="rules.save",
                target_id=target.entity_id,
                ability="con",
                dc=dc,
                advantage=(),
                disadvantage=(),
                is_magical=False,
            ),
            rng,
        )

    check, _ = roll_damage_concentration(target.entity_id, amount, constitution_save)
    return check


def evaluate_concentration_damage_check(
    request: ConcentrationDamageCheckRequest, *, loader: AssetLoader
) -> ConcentrationDamageCheckResult:
    """Return the Concentration Saving Throw or automatic decision for settled damage.

    Invalid typed input and rule bindings raise. Unsupported save dependencies carry an
    error and no RNG or rules evidence. An active group and its removal belong to the host.
    """
    request = ConcentrationDamageCheckRequest.model_validate(deepcopy(request))
    verify_ruleset(request.ruleset_binding, loader)
    target = request.target
    ended = _ends_concentration(target)
    failure = None
    if target.is_alive:
        if ended:
            failure = save_condition_failure(target, loader, include_implied=True)
        elif target.hp_current <= 0:
            failure = "target lacks settled zero-HP lifecycle facts"
        elif request.amount == 0:
            failure = save_condition_failure(target, loader, include_implied=True)
        elif target.weapon_mastery_slugs or target.fighting_styles:
            failure = "unreviewed fighting style or weapon mastery dependencies"
        elif any(c.condition == Condition.EXHAUSTION for c in target.conditions):
            failure = "exhaustion modifiers are outside this fixed-actor save profile"
        else:
            failure = concentration_save_identity_failure(target, loader) or save_actor_failure(
                target,
                loader,
                reviewed_identity=True,
                reviewed_concentration=True,
                include_implied_conditions=True,
            )
    error = RuleError(code="concentration.dependencies", reason=failure) if failure else None
    check = None
    transition = None
    outcome: Literal["retained", "broken", "ended", "unsupported"] = "unsupported"
    if error is None:
        rng = request.rng_context.state.restore()
        if not ended and request.amount:
            check = _snapshot_concentration_check(target, request.amount, rng)
        transition = RNGTransition.between(request.rng_context, rng)
        outcome = "ended" if ended else "broken" if check and not check.succeeded else "retained"
    result = ConcentrationDamageCheckResult(
        target_id=target.entity_id,
        damage_instance_id=request.damage_instance_id,
        damage_amount=request.amount,
        input_ruleset_binding=request.ruleset_binding,
        outcome=outcome,
        check=check,
        rng_transition=transition,
        error=error,
    )
    result.verify_request(request)
    return result


class ResolvedDamageInstance(EvaluationModel):
    """Internal calculation input after defense resolution, exactly one packet."""

    amount: Annotated[int, Field(gt=0)]
    damage_type: DamageType
    is_crit: bool


class ConcentrationDamagePayload(EvaluationModel):
    """Describe explicit damage evidence used by concentration candidate evaluation."""

    target_id: Annotated[str, Field(min_length=1)]
    source_id: Annotated[str, Field(min_length=1)]
    instances: Annotated[tuple[ResolvedDamageInstance, ...], Field(min_length=1)]


class ConcentrationDamageRequest(EvaluationModel):
    """Bind concentration damage input to snapshot, rules identity and RNG context."""

    schema_version: EvaluationVersion
    session_id: Annotated[str, Field(min_length=1)]
    command_id: Annotated[str, Field(min_length=1)]
    operation_kind: Literal["candidate.damage"]
    actor_id: Annotated[str, Field(min_length=1)]
    payload: ConcentrationDamagePayload
    state_snapshot: CombatSnapshot
    ruleset_binding: RulesetBinding
    rng_context: RNGContext


def hold_person_member_failure(
    effect: EffectState,
    clock: OngoingEffectLifecycle,
    state: CombatState,
    source_id: str,
    spell: Spell,
) -> str | None:
    """Validate one member against the pinned Hold Person definition and combat clock."""
    identity = (effect.target_id, effect.id, effect.origin)
    activity = spell.activities[0]
    assert isinstance(activity, SaveActivity)
    binding = activity.effects[0]
    assert binding.lifecycle is not None
    definition = next(p for p in spell.passive_effects if p.id == binding.id)
    app = effect.lifecycle
    if app is None or (
        app.source_id != source_id
        or app.source_kind != "spell"
        or app.source_slug != spell.slug
        or app.activity_id != activity.id
        or app.save_ability != "wis"
        or app.save_dc is None
        or app.save_dc < 0
        or not app.is_magical
        or identity[0] == source_id
    ):
        return "wrong or incomplete effect source/target/save capture"
    expected = bind_effect_lifecycle(
        passive_effect_to_active_effect(definition, target_id=identity[0], caster_id=source_id),
        binding.lifecycle,
        source_id=source_id,
        source_kind="spell",
        source_slug=spell.slug,
        activity_id=activity.id,
        save_ability="wis",
        save_dc=app.save_dc,
        is_magical=True,
    )
    # Actual cast marks concentration on the applied passive effect.
    expected = expected.model_copy(update={"flags": {**expected.flags, "concentration": True}})
    if effect != effect_state(expected):
        return "effect or condition lineage differs from the captured pinned definition"
    if (
        _canonical(clock.application) != _canonical(app)
        or clock.identity != identity
        or not (
            1 <= clock.applied_turn_serial <= state.turn_serial
            and 1 <= clock.applied_round <= state.round_number
        )
    ):
        return "lifecycle application or clock mismatch"
    last = clock.last_repeat_turn_serial
    if last is not None and not clock.applied_turn_serial <= last <= state.turn_serial:
        return "repeat clock is outside combat history"
    expected_clock = OngoingEffectLifecycle.from_application(
        identity, clock.application, clock.applied_turn_serial, clock.applied_round
    )
    if clock != replace(expected_clock, last_repeat_turn_serial=last):
        return "lifecycle expiry contradicts captured rule"
    return None


def concentration_support_failure(
    snapshot: CombatSnapshot,
    target_id: str,
    loader: AssetLoader,
    *,
    composed: bool = False,
    turn_lifecycle: bool = False,
    reviewed_dying_source: bool = False,
) -> str | None:
    """Check whether all concentration dependencies fit the admitted profile."""
    state = snapshot.combat_state
    if (
        composed
        and not turn_lifecycle
        and state.initiative_ids[state.current_turn_index] == target_id
    ):
        return "source turn-end concentration expiry is not migrated for this operation"
    actors = {a.entity_id: a for a in snapshot.character_states}
    caster = actors.get(target_id)
    if (
        caster is None
        or not caster.is_alive
        or (caster.hp_current <= 0 and not reviewed_dying_source)
        or target_id in state.dead_ids
        or set(state.concentration_chain) != {target_id}
        or set(state.concentration_rounds_remaining) != {target_id}
    ):
        return "exactly one living conscious complete concentration source is required"
    chain = state.concentration_chain[target_id]
    if (
        not chain
        or len(set(chain)) != len(chain)
        or state.concentration_rounds_remaining[target_id] not in range(1, 11)
    ):
        return "invalid concentration duration or duplicate lineage"
    effects = {(e.target_id, e.id, e.origin): e for e in snapshot.effect_states}
    clocks = {r.identity: r for r in state.effect_lifecycles}
    links = {r.identity: r for r in state.conditions_by_effect}
    anchor = len(snapshot.effect_states) == 1 and bool(
        snapshot.effect_states[0].flags.get("concentration_anchor")
    )
    clock_ids = set() if anchor else set(chain)
    if (
        not (
            len(effects)
            == len(snapshot.effect_states)
            == len(chain)
            == len(links)
            == len(state.conditions_by_effect)
        )
        or set(chain) != set(effects)
        or set(clocks) != clock_ids
        or len(state.effect_lifecycles) != len(clock_ids)
        or set(chain) != set(links)
    ):
        return "effect graph is incomplete, duplicated or has unrelated members"
    if loader.get_condition("paralyzed") != get_default_ruleset().get_condition("paralyzed"):
        return "condition clauses differ from the reviewed pinned projection"
    spell = loader.get_spell("hold-person")
    if spell is None or spell != get_default_ruleset().get_spell("hold-person"):
        return "Hold Person differs from the reviewed pinned declaration"
    if anchor and (
        snapshot.effect_states[0] != effect_state(concentration_anchor(spell, target_id))
        or links[chain[0]].statuses
        or caster.concentration_effect_id != snapshot.effect_states[0].id
    ):
        return "anchor differs from the exact canonical empty caster-side effect"
    for identity in () if anchor else chain:
        effect, clock, link = effects[identity], clocks[identity].state, links[identity]
        if identity[0] not in actors:
            return "wrong or incomplete effect source/target/save capture"
        if failure := hold_person_member_failure(effect, clock, state, target_id, spell):
            return failure
        if caster.concentration_effect_id != effect.id or link.statuses != ["paralyzed"]:
            return "effect or condition lineage differs from the captured pinned definition"

    identity_failure = partial(
        concentration_identity_failure, snapshot=snapshot, loader=loader, composed=composed
    )
    for actor in actors.values():
        failure = identity_failure(actor)
        if failure:
            return failure
        expected_ids = [i[1] for i in chain if i[0] == actor.entity_id and not anchor]
        if expected_ids:
            if "paralyzed" in actor.condition_immunities:
                return "linked condition contradicts target immunity"
            if len(expected_ids) != 1 or len(actor.conditions) != 1:
                return "overlapping conditions require a wider lineage contract"
            c = actor.conditions[0]
            if (
                c.condition != "paralyzed"
                or c.source_effect_id != expected_ids[0]
                or c.source_entity_id != "implied:effect"
                or c.scope != "combat"
                or c.duration_rounds is not None
                or c.save_dc is not None
                or c.applied_round != 0
                or c.exhaustion_level != 1
            ):
                return "condition provenance mismatch"
        elif actor.conditions:
            return "unreviewed condition dependency"
        if actor.entity_id != target_id and actor.concentration_effect_id is not None:
            return "unlinked concentration source"
        failure = save_actor_failure(
            actor, loader, reviewed_identity=True, reviewed_concentration=True
        )
        if failure:
            return failure
    return snapshot_support_failure(
        snapshot,
        actor_dependencies=identity_failure,
        reviewed_effects=True,
        # This profile validates its linked conditions independently of plain Pass.
        reviewed_dying=reviewed_dying_source,
        movement=turn_lifecycle,
        reviewed_linked_hold_conditions=turn_lifecycle,
    )


def concentration_identity_failure(
    actor: CharacterStateV2, *, snapshot: CombatSnapshot, loader: AssetLoader, composed: bool
) -> str | None:
    """Check concentration source/target and effect identity consistency."""
    if actor.weapon_mastery_slugs:
        return "trained weapon mastery execution is not migrated"
    if composed and (actor.class_slug or actor.classes):
        from dnd5e_engine.evaluation_class_dependencies import class_dependencies

        return class_dependencies(actor, snapshot, loader, get_default_ruleset(), equipped=True)
    if actor.fighting_styles:
        return "fighting style dependencies require a reviewed class profile"
    return damage_save_identity_failure(actor, loader)


class ConcentrationComputation(CombatComputation):
    """Only this evaluation's explicit existing graph and damaged actors."""

    def __init__(self, snapshot: CombatSnapshot, rng: random.Random) -> None:
        """Initialize combat candidates and a separate working effect collection."""
        super().__init__(snapshot, rng)
        self.effects = list(snapshot.effect_states)

    def emit(self, event: CombatEvent) -> None:
        """Append mechanical event evidence and fold its consequences into this candidate
        computation.
        """
        super().emit(event)
        if (
            isinstance(event, ConditionApplied)
            and conditions_break_concentration([event.condition])
            and any(c.condition == event.condition for c in self.actors[event.target_id].conditions)
            and event.target_id in self.state.concentration_chain
        ):
            self.drop(event.target_id)

    def record_death(self, event: Death, killer: str | None) -> None:
        """Drop a dying concentration source before recording the candidate death and its
        evidence.
        """
        if event.target_id in self.state.concentration_chain:
            self.drop(event.target_id)
        super().record_death(event, killer)

    def end_death_anchored_effects(self, actor_id: str) -> None:
        """Use the existing graph end rules for death and Turn-anchored expiry."""
        if actor_id in self.state.concentration_chain:
            self.drop(actor_id)
        anchored = {
            record.identity
            for record in self.state.effect_lifecycles
            if record.state.expires_at_anchor_death(actor_id)
        }
        for effect in tuple(self.effects):
            if (identity := effect_identity(effect)) in anchored:
                self.expire_linked_effect(identity, "source_dead")

    def damage_completed(self, damage: DamageInstanceContext) -> None:
        # Typed completed facts include all post-defense types, even damage
        # absorbed by temporary HP. Zero damage does not trigger a save.
        """Resolve concentration on positive damage, then settle zero-HP consequences and
        stage evidence.
        """
        if damage.amount > 0 and damage.target_id in self.state.concentration_chain:
            original = next(
                a for a in self.snapshot.character_states if a.entity_id == damage.target_id
            )
            check = _snapshot_concentration_check(
                actor_state(self.actors[damage.target_id], original),
                damage.amount,
                self.rng,
            )
            self.events.append(check)
            if not check.succeeded:
                self.drop(damage.target_id)
        super().damage_completed(damage)

    def drop(self, source_id: str, *, reason: EffectExpiryReason = "concentration_drop") -> None:
        """Remove the candidate concentration chain and its linked effects."""
        for identity in tuple(self.state.concentration_chain[source_id]):
            self.events.append(ConcentrationDropped(target_id=source_id, effect_name=identity[1]))
            self.expire_linked_effect(identity, reason)

    def expire_linked_effect(self, identity: EffectIdentity, reason: EffectExpiryReason) -> None:
        """End the exact linked instance and retain any other status providers."""
        effect = next(e for e in self.effects if effect_identity(e) == identity)
        target = effect.target_id
        source_id = effect.lifecycle.source_id if effect.lifecycle else effect.target_id
        link = next(r for r in self.state.conditions_by_effect if r.identity == identity)
        self.events.append(
            EffectExpired(
                target_id=target,
                effect_id=effect.id,
                origin=effect.origin,
                effect_instance_id=effect.effect_instance_id,
                reason=reason,
            )
        )
        self.effects.remove(effect)
        shared = {
            status
            for other in self.state.conditions_by_effect
            if other.identity != identity and other.identity[:2] == identity[:2]
            for status in other.statuses
        }
        actor = self.actors[target]
        conditions = conditions_after_effect_expiry(
            actor.conditions, effect.id, link.statuses, shared
        )
        actor = actor.model_copy(update={"conditions": conditions})
        ledger = self.state.movement_ledgers[target]
        self.actors[target] = actor.model_copy(
            update={"movement_remaining": ledger.remaining(self.speed(actor, ledger.active_mode))}
        )
        for status in link.statuses:
            if not any(condition.condition == status for condition in conditions):
                self.events.append(
                    ConditionRemoved(target_id=target, condition=cast(ConditionType, status))
                )
        chains = dict(self.state.concentration_chain)
        rounds = dict(self.state.concentration_rounds_remaining)
        if identity in chains.get(source_id, ()):
            remaining = concentration_chain_after_expiry(chains.pop(source_id), identity)
            if remaining:
                chains[source_id] = list(remaining)
            else:
                rounds.pop(source_id)
                self.actors[source_id] = self.actors[source_id].model_copy(
                    update={"concentration_effect_id": None}
                )
        self.state = self.state.model_copy(
            update={
                "concentration_chain": chains,
                "concentration_rounds_remaining": rounds,
                "effect_lifecycles": tuple(
                    r for r in self.state.effect_lifecycles if r.identity != identity
                ),
                "conditions_by_effect": tuple(
                    r for r in self.state.conditions_by_effect if r.identity != identity
                ),
            }
        )

    def candidate_state(self) -> CombatSnapshot:
        """Project this computation's working actors and components into a new candidate
        snapshot.
        """
        return super().candidate_state().model_copy(update={"effect_states": tuple(self.effects)})


def concentration_delta(before: CombatSnapshot, after: CombatSnapshot) -> StateDelta:
    """Project the admitted concentration candidate into guarded Delta operations.

    A separately admitted Sanctuary ward is inert to the concentration graph.
    Keep its exact ordered effect values fixed, then derive guarded operations
    from the concentration owner's own effect identities.
    """
    wards_before = tuple(e for e in before.effect_states if e.id == "effect:warded")
    if wards_before:
        wards_after = tuple(e for e in after.effect_states if e.id == "effect:warded")
        if wards_before != wards_after:
            raise EvaluationInvariantError("Sanctuary ward changed during concentration attack")
        before = before.model_copy(
            update={
                "effect_states": tuple(e for e in before.effect_states if e.id != "effect:warded")
            }
        )
        after = after.model_copy(
            update={
                "effect_states": tuple(e for e in after.effect_states if e.id != "effect:warded")
            }
        )
    state, new = before.combat_state, after.combat_state
    source = next(iter(state.concentration_chain))
    identities = {(e.target_id, e.id, e.origin) for e in after.effect_states}
    original_ids = {(e.target_id, e.id, e.origin) for e in before.effect_states}
    clock_ids = {(e.target_id, e.id, e.origin) for e in after.effect_states if e.lifecycle}
    chain = tuple(new.concentration_chain.get(source, ()))
    if (
        not identities <= original_ids
        or len(identities) != len(after.effect_states)
        or set(chain) != identities
        or len(chain) != len(identities)
        or {r.identity for r in new.effect_lifecycles} != clock_ids
        or len(new.effect_lifecycles) != len(clock_ids)
        or {r.identity for r in new.conditions_by_effect} != identities
        or len(new.conditions_by_effect) != len(identities)
        or set(new.concentration_chain) != ({source} if chain else set())
        or set(new.concentration_rounds_remaining) != ({source} if chain else set())
    ):
        raise EvaluationInvariantError("incomplete concentration graph transition")
    for old, new_actor in zip(before.character_states, after.character_states, strict=True):
        expected_concentration = (
            None if old.entity_id == source and not chain else old.concentration_effect_id
        )
        if new_actor.concentration_effect_id != expected_concentration:
            raise EvaluationInvariantError("unrepresented concentration source change")
    normalized = after.model_copy(
        update={
            "effect_states": before.effect_states,
            "character_states": tuple(
                a.model_copy(update={"concentration_effect_id": old.concentration_effect_id})
                for old, a in zip(before.character_states, after.character_states, strict=True)
            ),
            "combat_state": new.model_copy(
                update={
                    "concentration_chain": state.concentration_chain,
                    "concentration_rounds_remaining": state.concentration_rounds_remaining,
                    "effect_lifecycles": state.effect_lifecycles,
                    "conditions_by_effect": state.conditions_by_effect,
                }
            ),
        }
    )
    base = attack_delta(before, normalized)
    actor = next(a for a in before.character_states if a.entity_id == source)
    assert actor.concentration_effect_id is not None
    ops = list(base.operations)
    next_id = actor.concentration_effect_id if chain else None
    next_rounds = new.concentration_rounds_remaining.get(source)
    if (next_id, chain, next_rounds) != (
        actor.concentration_effect_id,
        tuple(state.concentration_chain[source]),
        state.concentration_rounds_remaining[source],
    ):
        ops.append(
            ConcentrationUpdate(
                kind="combat.concentration_update",
                combat_id=state.combat_id,
                source_id=source,
                expected_effect_id=actor.concentration_effect_id,
                expected_chain=tuple(state.concentration_chain[source]),
                expected_rounds=state.concentration_rounds_remaining[source],
                effect_id=next_id,
                chain=chain,
                rounds=next_rounds,
            )
        )
    for effect in before.effect_states:
        identity = (effect.target_id, effect.id, effect.origin)
        old_clock = next((r for r in state.effect_lifecycles if r.identity == identity), None)
        old_link = next(r for r in state.conditions_by_effect if r.identity == identity)
        new_effect = next(
            (e for e in after.effect_states if (e.target_id, e.id, e.origin) == identity), None
        )
        new_clock = next((r for r in new.effect_lifecycles if r.identity == identity), None)
        new_link = next((r for r in new.conditions_by_effect if r.identity == identity), None)
        if (effect, old_clock, old_link) == (new_effect, new_clock, new_link):
            continue
        ops.append(
            EffectLifecycleUpdate(
                kind="combat.effect_lifecycle_update",
                combat_id=state.combat_id,
                identity=identity,
                expected_effect=effect,
                effect=new_effect,
                expected_lifecycle=old_clock,
                lifecycle=new_clock,
                expected_lineage=old_link,
                lineage=new_link,
            )
        )
    return StateDelta(expected_world_version=before.world_version, operations=tuple(ops))


def evaluate_concentration_candidate(
    request: ConcentrationDamageRequest, *, loader: AssetLoader
) -> RuleEvaluationResult:
    """Evaluate concentration damage against fixed input and return an uncommitted
    candidate.
    """
    request = ConcentrationDamageRequest.model_validate(deepcopy(request))
    verify_ruleset(request.ruleset_binding, loader)
    snapshot, payload = request.state_snapshot, request.payload
    if request.session_id != snapshot.session_id or request.actor_id != payload.source_id:
        raise ValueError("candidate source/session identity mismatch")

    class Identity(TypedDict):
        """Describe identity fields shared by the concentration candidate result."""

        schema_version: EvaluationVersion
        session_id: str
        command_id: str
        input_world_version: int
        input_ruleset_binding: RulesetBinding
        read_set: tuple[ReadVersion, ...]

    common: Identity = dict(
        schema_version=request.schema_version,
        session_id=request.session_id,
        command_id=request.command_id,
        input_world_version=snapshot.world_version,
        input_ruleset_binding=request.ruleset_binding,
        read_set=(
            ReadVersion(kind="world", ref=request.session_id, version=snapshot.world_version),
        ),
    )
    actors = {a.entity_id: a for a in snapshot.character_states}
    if (
        payload.source_id not in actors
        or payload.target_id not in actors
        or not actors[payload.source_id].is_alive
    ):
        failure: str | None = "damage source/target is absent or source is dead"
    else:
        failure = concentration_support_failure(snapshot, payload.target_id, loader)
    if failure:
        return RuleEvaluationResult(
            **common,
            status="unsupported",
            state_delta=None,
            proposed_events=(),
            stage_facts=None,
            rng_transition=None,
            choice=None,
            error=RuleError(code="concentration.dependencies", reason=failure),
        )
    rng = request.rng_context.state.restore()
    computation = ConcentrationComputation(snapshot, rng)
    for instance in payload.instances:
        identity = computation.next_damage_id(payload.target_id, payload.source_id)
        computation.emit(
            DamageApplied(
                target_id=payload.target_id,
                amount=instance.amount,
                damage_type=instance.damage_type,
                is_overkill=False,
                source_actor_id=payload.source_id,
                source_id="candidate:resolved-damage",
                damage_instance_id=identity,
                is_crit=instance.is_crit,
            )
        )
        computation.damage_completed(
            DamageInstanceContext(
                target_id=payload.target_id,
                damage_instance_id=identity,
                source_id="candidate:resolved-damage",
                source_actor_id=payload.source_id,
                amount=instance.amount,
                damage_types=(instance.damage_type,),
            )
        )
    computed = computation.result()
    after = computed.candidate_state
    return RuleEvaluationResult(
        **common,
        status="accepted",
        state_delta=concentration_delta(snapshot, after),
        proposed_events=computed.proposed_events,
        stage_facts=EventStageFacts.uncovered("complex_effects_or_reactions"),
        rng_transition=RNGTransition.between(request.rng_context, rng),
        choice=None,
        error=None,
    )
