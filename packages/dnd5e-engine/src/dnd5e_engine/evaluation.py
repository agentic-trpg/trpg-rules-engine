"""Executable local stateless API. State Machine alone commits the returned proposal."""

import copy
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypedDict

from dnd5e_srd_data.loader import AssetLoader
from pydantic import ValidationError

from dnd5e_engine import attack_rules
from dnd5e_engine.action_policy import grant_payment_for_effect
from dnd5e_engine.activities.context import AttackHitContext
from dnd5e_engine.attack_advantage import (
    faerie_fire_attack_sources,
    faerie_fire_binding_failure,
)
from dnd5e_engine.evaluation_attack import (
    HasteAttackResult,
    attack_sight_values,
    empty_position_advantage_sight_values,
    execute_attack,
    execute_empty_attack,
)
from dnd5e_engine.evaluation_check_facts import AttackVisualEffectFact, CreatureSightFact
from dnd5e_engine.evaluation_checks import evaluate_check
from dnd5e_engine.evaluation_closure import evaluate_closure
from dnd5e_engine.evaluation_computation import CombatComputation
from dnd5e_engine.evaluation_contracts import (
    CombatIntentPayload,
    EvaluationVersion,
    ExplorationEnvironmentalSpellCastPayload,
    ExplorationSpellCastPayload,
    ReadVersion,
    RuleError,
    RuleEvaluationRequest,
    RuleEvaluationResult,
)
from dnd5e_engine.evaluation_effects import EffectState
from dnd5e_engine.evaluation_equipment_dependencies import snapshot_equipment_kind_failure
from dnd5e_engine.evaluation_items import evaluate_exploration_item, evaluate_item
from dnd5e_engine.evaluation_movement import evaluate_movement
from dnd5e_engine.evaluation_opportunity import ordinary_attack_opportunity_failure
from dnd5e_engine.evaluation_pre_attack import (
    MultipleSanctuaryApplicationsError,
    PreAttackResolution,
    prepare_pre_attack,
    resolve_pre_attack,
)
from dnd5e_engine.evaluation_preflight import (
    AttackAdmission,
    AttackPlan,
    EmptyAttackPlan,
    prepare_attack,
)
from dnd5e_engine.evaluation_projection import EvaluationInvariantError, attack_delta
from dnd5e_engine.evaluation_rest import evaluate_rest
from dnd5e_engine.evaluation_rng import RNGContext, RNGState, RNGTransition
from dnd5e_engine.evaluation_ruleset import RulesetBinding, get_default_ruleset, verify_ruleset
from dnd5e_engine.evaluation_saves import _held_inspiration, evaluate_save
from dnd5e_engine.evaluation_spell_termination import (
    SPELL_TERMINATION_SCHEMA_VERSION,
    WorldSpellEnd,
    spell_cast_ends,
    verify_cast_applications,
)
from dnd5e_engine.evaluation_spells import evaluate_invocation
from dnd5e_engine.evaluation_stages import EventStageFacts
from dnd5e_engine.evaluation_state import CombatSnapshot
from dnd5e_engine.evaluation_turn import TurnEvaluation, _refuse, evaluate_turn_candidate
from dnd5e_engine.events import IntentSubmitted
from dnd5e_engine.lib_loader import scoped_lib_loader
from dnd5e_engine.outcome_rules import derive_ended_reason
from dnd5e_engine.turn_rules import (
    ordinary_action_payment,
    record_budget_changes,
    spend_attack_budget,
)

_logger = logging.getLogger(__name__)


class _ResultIdentity(TypedDict):
    """Describe request-associated identity fields copied into an evaluation result."""

    schema_version: EvaluationVersion
    session_id: str
    command_id: str
    input_world_version: int
    input_ruleset_binding: RulesetBinding
    read_set: tuple[ReadVersion, ...]


def _turn_result(
    common: _ResultIdentity,
    outcome: TurnEvaluation,
    *,
    candidate_state: CombatSnapshot | None = None,
) -> RuleEvaluationResult:
    """One computation supplies both mechanical results and independent coverage."""
    return RuleEvaluationResult(
        **common,
        status=outcome["status"],
        state_delta=outcome["state_delta"],
        proposed_events=outcome["proposed_events"],
        stage_facts=_stage_coverage(outcome["status"], outcome.get("stage_facts")),
        rng_transition=outcome["rng_transition"],
        choice=outcome["choice"],
        error=outcome["error"],
        candidate_state=candidate_state or outcome.get("candidate_state"),
    )


def _result_identity(request: RuleEvaluationRequest) -> _ResultIdentity:
    """Build the shared identity and world-version read fence for one result."""
    return dict(
        schema_version=request.schema_version,
        session_id=request.session_id,
        command_id=request.command_id,
        input_world_version=request.state_snapshot.world_version,
        input_ruleset_binding=request.ruleset_binding,
        read_set=(
            ReadVersion(
                kind="world", ref=request.session_id, version=request.state_snapshot.world_version
            ),
        ),
    )


def _equipment_rejection(
    request: RuleEvaluationRequest, loader: AssetLoader, common: _ResultIdentity
) -> RuleEvaluationResult | None:
    """Return the existing equipment capability refusal, if the snapshot needs one."""
    failure = snapshot_equipment_kind_failure(request.state_snapshot, loader)
    if failure is None:
        return None
    return RuleEvaluationResult(
        **common,
        status="unsupported",
        state_delta=None,
        proposed_events=(),
        stage_facts=None,
        rng_transition=None,
        choice=None,
        error=RuleError(code="snapshot.capability", reason=failure),
    )


def _opportunity_attack_rejection(
    snapshot: CombatSnapshot, loader: AssetLoader, common: _ResultIdentity
) -> RuleEvaluationResult | None:
    """Validate a retained opportunity decision before an unrelated ordinary attack."""
    failure = ordinary_attack_opportunity_failure(snapshot, loader)
    if failure:
        return _turn_result(common, _refuse("unsupported", "attack.reaction", failure))
    return None


def _attack_sight_rejection(
    request: RuleEvaluationRequest, plan: AttackPlan, common: _ResultIdentity
) -> RuleEvaluationResult | None:
    """Refuse missing directional sight before attack payment or RNG restore."""
    if not isinstance(request.state_snapshot, CombatSnapshot):
        raise EvaluationInvariantError("attack sight requires a combat snapshot")
    if (
        attack_sight_values(
            request.state_snapshot,
            plan,
            request.creature_sight_facts,
            directional=request.schema_version == "engine-evaluation/49",
        )
        is None
    ):
        return _turn_result(
            common,
            _refuse("unsupported", "attack.sight", "attack requires exact creature sight facts"),
        )
    return None


def _stage_coverage(status: str, facts: EventStageFacts | None = None) -> EventStageFacts | None:
    """Select complete or explicitly uncovered event-stage metadata for this result."""
    if status != "accepted":
        return None
    return (
        facts if facts is not None else EventStageFacts.uncovered("operation_not_in_stage_profile")
    )


def evaluate_bound_save(
    request: RuleEvaluationRequest, *, loader: AssetLoader
) -> RuleEvaluationResult:
    """Evaluate a bound save synchronously inside one already admitted world stage.

    This pure local entry retains the ordinary save's binding, equipment, typed
    result and RNG checks. Nested world actions have no player choice window.
    """
    return _evaluate_bound_save(request, loader=loader, action_choice=False)


def evaluate_bound_action_save(
    request: RuleEvaluationRequest, *, loader: AssetLoader
) -> RuleEvaluationResult:
    """Roll an action-owned save before its host opens a durable Inspiration choice.

    The original save remains uncommitted. Only a caller that owns the complete
    enclosing action and its continuation may use this variant.
    """
    return _evaluate_bound_save(request, loader=loader, action_choice=True)


def _evaluate_bound_save(
    request: RuleEvaluationRequest, *, loader: AssetLoader, action_choice: bool
) -> RuleEvaluationResult:
    """Share bound save admission while preserving the nested-choice boundary."""
    request = RuleEvaluationRequest.model_validate(copy.deepcopy(request))
    if request.operation_kind != "rules.save":
        raise ValueError("Expected a typed saving throw request")
    verify_ruleset(request.ruleset_binding, loader)
    common = _result_identity(request)
    if equipment_rejection := _equipment_rejection(request, loader, common):
        result = equipment_rejection
    elif not action_choice and any(
        effect.target_id == request.actor_id
        and not effect.disabled
        and _held_inspiration(effect, loader)
        for effect in request.state_snapshot.effect_states
    ):
        result = _turn_result(
            common,
            _refuse("unsupported", "save.choice", "Nested saves cannot open an Inspiration choice"),
        )
    else:
        result = _turn_result(common, evaluate_save(request, loader))
    result.verify_request(request, loader=loader)
    return result


@dataclass(frozen=True)
class PendingPreAttackChoice:
    """Hold an uncommitted save prefix and RNG state for one in-process retarget choice."""

    original_request: RuleEvaluationRequest
    current_request: RuleEvaluationRequest
    saves: tuple[PreAttackResolution, ...]
    rng_state: RNGState
    blocked_target_ids: frozenset[str]
    action_grant: EffectState | None


class AttackStageFactError(ValueError):
    """Report an unrecoverable stage fact request before publishing a candidate."""

    def __init__(self, stage: str, reason: str):
        """Keep the stage and non-sensitive failure reason for a typed result."""
        super().__init__(reason)
        self.stage = stage


def _attack_stage_error(
    request: RuleEvaluationRequest, error: AttackStageFactError
) -> RuleEvaluationResult:
    """Reject one uncommitted staged candidate with its owning stage code."""
    result = RuleEvaluationResult(
        **_result_identity(request),
        status="unsupported",
        state_delta=None,
        proposed_events=(),
        stage_facts=None,
        rng_transition=None,
        choice=None,
        error=RuleError(code=f"attack.stage{error.stage}_facts", reason=str(error)),
    )
    result.verify_request(request)
    return result


def _merge_pre_attack_result(
    original: RuleEvaluationRequest,
    current: RuleEvaluationRequest,
    saves: tuple[PreAttackResolution, ...],
    result: RuleEvaluationResult,
) -> tuple[RuleEvaluationRequest, RuleEvaluationResult]:
    """Publish a save prefix only with a completed attack, never on later failure."""
    if result.status != "accepted":
        if result.proposed_events or result.rng_transition is not None:
            raise ValueError("failed final attack cannot publish a save prefix")
        return current, result
    if result.rng_transition is None:
        raise ValueError("accepted final attack requires an RNG transition")
    transition = RNGTransition(
        stream_id=original.rng_context.stream_id,
        input_version=original.rng_context.version,
        input_state=original.rng_context.state,
        next_state=result.rng_transition.next_state,
        state_changed=original.rng_context.state != result.rng_transition.next_state,
    )
    merged = result.model_copy(
        update={
            "proposed_events": tuple(save.save for save in saves) + result.proposed_events,
            "rng_transition": transition,
            "stage_facts": EventStageFacts.uncovered("complex_mechanics"),
        }
    )
    merged.verify_request(current)
    return current, merged


def _same_pre_attack_dependencies(before: CombatSnapshot, after: CombatSnapshot) -> bool:
    """Allow a retarget ray refresh while keeping the already rolled save's facts fixed."""
    return (
        before.snapshot_schema_version == after.snapshot_schema_version
        and before.session_id == after.session_id
        and before.world_version == after.world_version
        and before.character_states == after.character_states
        and before.combat_state == after.combat_state
        and before.effect_states == after.effect_states
        and before.inventory_state == after.inventory_state
        and before.resource_state == after.resource_state
        and before.casting_state == after.casting_state
        and before.scene_state.model_dump(exclude={"grid"})
        == after.scene_state.model_dump(exclude={"grid"})
    )


async def _continue_pre_attack(
    original: RuleEvaluationRequest,
    current: RuleEvaluationRequest,
    saves: tuple[PreAttackResolution, ...],
    rng_state: RNGState,
    blocked: frozenset[str],
    loader: AssetLoader,
    after_gate: Callable[[RuleEvaluationRequest, AttackPlan], RuleEvaluationRequest] | None = None,
    admission: AttackAdmission | None = None,
) -> tuple[RuleEvaluationRequest, RuleEvaluationResult] | PendingPreAttackChoice:
    """Recheck a chosen target, then finish from its saved RNG without rerolling.

    The optional host callback fills only the reached post-gate stage. It
    receives fixed RE inputs and must not commit a candidate or advance RNG.
    """
    snapshot = current.state_snapshot
    payload = current.payload
    if not isinstance(snapshot, CombatSnapshot) or not isinstance(payload, CombatIntentPayload):
        raise TypeError("pre-attack continuation requires a combat attack")
    with scoped_lib_loader(loader):
        if admission is None:
            admission = prepare_attack(
                snapshot, current.actor_id, payload, loader, common_weapons=True
            )
        if admission.status != "accepted" or not isinstance(admission.plan, AttackPlan):
            raise ValueError("chosen target failed attack admission")
        sight = attack_sight_values(
            snapshot, admission.plan, current.creature_sight_facts, directional=True
        )
        if sight is None:
            if after_gate is not None:
                return current, _attack_stage_error(
                    current,
                    AttackStageFactError("102", "required directed sight facts remain unavailable"),
                )
            raise ValueError("chosen target requires exact directed sight facts")
        if (
            faerie_fire_attack_sources(
                current.faerie_fire_visual_facts,
                target_id=admission.plan.target.entity_id,
                attacker_sees_target=sight.attacker_sees_target,
            )
            is None
        ):
            if after_gate is not None:
                return current, _attack_stage_error(
                    current,
                    AttackStageFactError("102", "required visual effect facts remain unavailable"),
                )
            raise ValueError("chosen target requires exact visual effect facts")
        if failure := faerie_fire_binding_failure(current.faerie_fire_visual_facts, loader):
            raise ValueError(failure)
        try:
            gate = prepare_pre_attack(snapshot, admission.plan, loader)
        except MultipleSanctuaryApplicationsError as error:
            _logger.warning(
                "Attack stage 103 found conflicting Sanctuary instances: %r",
                error.effect_instances,
            )
            return current, _attack_stage_error(
                current,
                AttackStageFactError("103", "conflicting pre-attack protection facts"),
            )
    if gate is not None:
        rng = rng_state.restore()
        resolution = resolve_pre_attack(gate, rng)
        saves += (resolution,)
        rng_state = RNGState.capture(rng)
        if resolution.decision == "choose_or_lose":
            return PendingPreAttackChoice(
                original,
                current,
                saves,
                rng_state,
                blocked | {gate.target_id},
                admission.plan.action_grant,
            )
    if after_gate is not None:
        try:
            filled = RuleEvaluationRequest.model_validate(after_gate(current, admission.plan))
        except AttackStageFactError as error:
            return current, _attack_stage_error(current, error)
        except ValidationError:
            return current, _attack_stage_error(
                current, AttackStageFactError("104", "invalid post-gate fact shape")
            )
        if (
            filled.session_id != current.session_id
            or filled.command_id != current.command_id
            or filled.actor_id != current.actor_id
            or filled.payload != current.payload
            or filled.state_snapshot != current.state_snapshot
            or filled.rng_context != current.rng_context
            or filled.ruleset_binding != current.ruleset_binding
        ):
            return current, _attack_stage_error(
                current, AttackStageFactError("104", "post-gate facts changed fixed attack input")
            )
        current = filled
    advanced = current.model_copy(
        update={
            "rng_context": RNGContext(
                stream_id=current.rng_context.stream_id,
                version=current.rng_context.version,
                state=rng_state,
            )
        }
    )
    result = await _evaluate(advanced, loader=loader, attack_admission=admission)
    return _merge_pre_attack_result(original, current, saves, result)


async def evaluate_attack_with_gate(
    request: RuleEvaluationRequest,
    *,
    loader: AssetLoader | None = None,
    after_gate: Callable[[RuleEvaluationRequest, AttackPlan], RuleEvaluationRequest] | None = None,
) -> tuple[RuleEvaluationRequest, RuleEvaluationResult] | PendingPreAttackChoice:
    """Evaluate an attack with its admitted target's pre-roll save when applicable.

    Resolve a cell aim through ordinary admission before deciding whether its
    actual occupant has a gate. Empty aims retain the ordinary legality,
    payment, sight and disclosure checks without drawing a save.
    """
    request = RuleEvaluationRequest.model_validate(copy.deepcopy(request))
    if (
        request.schema_version != "engine-evaluation/49"
        or request.operation_kind != "combat.intent"
        or not isinstance(request.state_snapshot, CombatSnapshot)
        or not isinstance(request.payload, CombatIntentPayload)
        or request.payload.intent_type != "attack"
    ):
        raise ValueError("gate evaluation requires an evaluation/49 combat attack")
    assets = loader if loader is not None else get_default_ruleset()
    verify_ruleset(request.ruleset_binding, assets)
    wards = tuple(
        effect
        for effect in request.state_snapshot.effect_states
        if effect.id == "effect:warded" and not effect.disabled
    )
    if not wards and after_gate is None:
        return request, await _evaluate(request, loader=assets)
    target_id = request.payload.target_id
    admission = None
    if target_id is None:
        with scoped_lib_loader(assets):
            admission = prepare_attack(
                request.state_snapshot,
                request.actor_id,
                request.payload,
                assets,
                common_weapons=True,
            )
        if admission.status == "accepted" and isinstance(admission.plan, AttackPlan):
            target_id = admission.plan.target.entity_id
    if not any(effect.target_id == target_id for effect in wards) and after_gate is None:
        return request, await _evaluate(request, loader=assets)
    if admission is None:
        with scoped_lib_loader(assets):
            admission = prepare_attack(
                request.state_snapshot,
                request.actor_id,
                request.payload,
                assets,
                common_weapons=True,
            )
    if admission.status != "accepted" or not isinstance(admission.plan, AttackPlan):
        return request, await _evaluate(request, loader=assets)
    return await _continue_pre_attack(
        request,
        request,
        (),
        request.rng_context.state,
        frozenset(),
        assets,
        after_gate,
        admission,
    )


async def resume_attack_after_gate(
    pending: PendingPreAttackChoice,
    target_id: str | None,
    *,
    loader: AssetLoader | None = None,
    creature_sight_facts: tuple[CreatureSightFact, ...] = (),
    state_snapshot: CombatSnapshot | None = None,
    faerie_fire_visual_facts: tuple[AttackVisualEffectFact, ...] | None = None,
    after_gate: Callable[[RuleEvaluationRequest, AttackPlan], RuleEvaluationRequest] | None = None,
) -> tuple[RuleEvaluationRequest, RuleEvaluationResult] | PendingPreAttackChoice:
    """Forfeit or retarget a blocked attack using only its retained save/RNG prefix."""
    assets = loader if loader is not None else get_default_ruleset()
    original = pending.original_request
    verify_ruleset(original.ruleset_binding, assets)
    if target_id is None:
        snapshot = original.state_snapshot
        assert isinstance(snapshot, CombatSnapshot)
        computation = CombatComputation(snapshot, pending.rng_state.restore())
        before = computation.actors[original.actor_id]
        computation.emit(
            IntentSubmitted(
                actor_id=original.actor_id,
                intent_type="attack",
                target_id=pending.current_request.payload.target_id,
            )
        )
        if pending.action_grant is None:
            actor = spend_attack_budget(
                before,
                new_action=attack_rules.attack_action_is_spent(before),
                attacks=1,
                payment=ordinary_action_payment(before),
            )
        else:
            actor = before.model_copy(update=grant_payment_for_effect(before, pending.action_grant))
        computation.actors[actor.entity_id] = record_budget_changes(before, actor)
        candidate = computation.result().candidate_state
        result = RuleEvaluationResult(
            **_result_identity(original),
            status="accepted",
            state_delta=attack_delta(snapshot, candidate),
            proposed_events=tuple(save.save for save in pending.saves) + tuple(computation.events),
            stage_facts=EventStageFacts.uncovered("complex_mechanics"),
            rng_transition=RNGTransition.between(original.rng_context, pending.rng_state.restore()),
            choice=None,
            error=None,
        )
        result.verify_request(original)
        return original, result
    if target_id in pending.blocked_target_ids:
        raise ValueError("blocked target cannot be selected again")
    original_snapshot = pending.current_request.state_snapshot
    assert isinstance(original_snapshot, CombatSnapshot)
    if state_snapshot is not None and not _same_pre_attack_dependencies(
        original_snapshot, state_snapshot
    ):
        raise ValueError("retarget snapshot changed already resolved save dependencies")
    payload = pending.current_request.payload
    assert isinstance(payload, CombatIntentPayload)
    current = pending.current_request.model_copy(
        update={
            "payload": payload.model_copy(update={"target_id": target_id, "target_cell": None}),
            "creature_sight_facts": creature_sight_facts,
            "faerie_fire_visual_facts": faerie_fire_visual_facts,
            "state_snapshot": state_snapshot or original_snapshot,
        }
    )
    current = RuleEvaluationRequest.model_validate(current)
    return await _continue_pre_attack(
        original,
        current,
        pending.saves,
        pending.rng_state,
        pending.blocked_target_ids,
        assets,
        after_gate,
    )


async def evaluate(
    request: RuleEvaluationRequest, *, loader: AssetLoader | None = None
) -> RuleEvaluationResult:
    """Evaluate independently: no registry, persistent handle, receipt or publication.

    Schema/binding/internal exceptions propagate independently of rule status.
    Pass freeze_ruleset(source) for overlays; omitted loader shares fixed bundled
    data. Raw mutable loaders retain full binding verification on every request
    and must remain stable during each call.
    """
    return await _evaluate(request, loader=loader)


async def _evaluate(  # noqa: C901 - attack sight adds one admission branch to this dispatcher
    request: RuleEvaluationRequest,
    *,
    loader: AssetLoader | None = None,
    before_hit: Callable[[AttackHitContext], None] | None = None,
    attack_admission: AttackAdmission | None = None,
) -> RuleEvaluationResult:
    """Execute the bound evaluation, optionally stopping at a private attack boundary."""
    request = RuleEvaluationRequest.model_validate(copy.deepcopy(request))
    assets = loader if loader is not None else get_default_ruleset()
    verify_ruleset(request.ruleset_binding, assets)
    if request.schema_version == SPELL_TERMINATION_SCHEMA_VERSION:
        base = request.without_spell_ends()
        facts = request.spell_end_facts
        assert facts is not None  # Validated by without_spell_ends().
        verify_cast_applications(request.actor_id, facts, assets)
        result = await _evaluate(base, loader=assets)
        delta = result.state_delta
        if delta is not None:
            ends = spell_cast_ends(request.actor_id, result.proposed_events, facts.applications)
            dispelled = {
                op.expected.identity
                for op in delta.operations
                if isinstance(op, WorldSpellEnd) and op.reason == "dispelled"
            }
            ends = tuple(end for end in ends if end.expected.identity not in dispelled)
            delta = delta.model_copy(update={"operations": (*delta.operations, *ends)})
        result = result.model_copy(
            update={"schema_version": request.schema_version, "state_delta": delta}
        )
        result.verify_request(request, loader=assets)
        return result
    common = _result_identity(request)
    if equipment_rejection := _equipment_rejection(request, assets, common):
        return equipment_rejection
    if request.operation_kind in {"combat.item", "world.use_item"}:
        item = (
            await evaluate_item(request, assets)
            if request.operation_kind == "combat.item"
            else evaluate_exploration_item(request, assets)
        )
        result = RuleEvaluationResult(**common, **item, stage_facts=_stage_coverage(item["status"]))
        result.verify_request(request)
        return result
    if request.operation_kind == "world.cast_activity":
        from dnd5e_engine.evaluation_cast_activity import evaluate_cast_activity

        result = _turn_result(common, evaluate_cast_activity(request, assets))
        result.verify_request(request)
        return result
    if request.operation_kind == "world.cast_spell_many":
        from dnd5e_engine.evaluation_multi_spells import evaluate_multi_spell

        result = _turn_result(common, evaluate_multi_spell(request, assets))
        result.verify_request(request)
        return result
    if request.operation_kind == "world.cast_spell":
        if isinstance(request.payload, ExplorationEnvironmentalSpellCastPayload):
            from dnd5e_engine.evaluation_environmental_spells import evaluate_environmental_spell

            outcome = evaluate_environmental_spell(request, assets)
        elif (
            isinstance(request.payload, ExplorationSpellCastPayload)
            and request.payload.target_ids is not None
        ):
            from dnd5e_engine.evaluation_ward_spells import evaluate_ward_spell

            outcome = evaluate_ward_spell(request, assets)
        else:
            from dnd5e_engine.evaluation_timed_spells import evaluate_exploration_spell

            outcome = evaluate_exploration_spell(request, assets)
        result = _turn_result(common, outcome)
        result.verify_request(request, loader=assets)
        return result
    if request.operation_kind == "rules.rest":
        result = _turn_result(common, evaluate_rest(request, assets))
        result.verify_request(request, loader=assets)
        return result
    if request.operation_kind == "rules.save":
        result = _turn_result(common, evaluate_save(request, assets))
        result.verify_request(request)
        return result
    if request.operation_kind == "rules.check":
        check = evaluate_check(request, assets)
        result = RuleEvaluationResult(
            **common, **check, stage_facts=_stage_coverage(check["status"])
        )
        result.verify_request(request)
        return result
    if request.operation_kind == "combat.close":
        closure = evaluate_closure(request, assets)
        result = RuleEvaluationResult(
            **common, **closure, stage_facts=_stage_coverage(closure["status"])
        )
        result.verify_request(request)
        return result
    if (
        request.operation_kind != "combat.intent"
        or not isinstance(request.state_snapshot, CombatSnapshot)
        or not isinstance(request.payload, CombatIntentPayload)
    ):
        return RuleEvaluationResult(
            **common,
            status="unsupported",
            state_delta=None,
            proposed_events=(),
            stage_facts=None,
            rng_transition=None,
            choice=None,
            error=RuleError(
                code="operation.capability", reason="operation execution is not migrated"
            ),
        )
    if request.payload.intent_type in {"cast_spell", "use_feature"}:
        result = _turn_result(common, evaluate_invocation(request, assets))
        result.verify_request(request)
        return result
    if request.payload.intent_type == "drop_concentration":
        from dnd5e_engine.evaluation_effect_release import evaluate_effect_release

        result = _turn_result(common, evaluate_effect_release(request, assets))
        result.verify_request(request)
        return result
    snapshot = request.state_snapshot
    if request.payload.intent_type in {"pass", "move", "dash", "dodge", "disengage"}:
        if request.payload.intent_type == "pass":
            proposal = evaluate_turn_candidate(request, assets)
            candidate = proposal.candidate_state
            combat = candidate.combat_state if candidate is not None else None
            terminal = combat is not None and derive_ended_reason(
                (), combat.party_ids, combat.encounter_ids, combat.dead_ids
            ) in {"victory", "defeat_tpk"}
            result = _turn_result(
                common, proposal.evaluation, candidate_state=candidate if terminal else None
            )
        else:
            result = _turn_result(common, evaluate_movement(request, assets))
        result.verify_request(request)
        return result
    if rejection := _opportunity_attack_rejection(snapshot, assets, common):
        return rejection
    with scoped_lib_loader(assets):
        admission = attack_admission or prepare_attack(
            snapshot, request.actor_id, request.payload, assets, common_weapons=True
        )
        if admission.status != "accepted":
            return RuleEvaluationResult(
                **common,
                status=admission.status,
                state_delta=None,
                proposed_events=(),
                stage_facts=None,
                rng_transition=None,
                choice=admission.choice,
                error=admission.error,
            )
        if admission.plan is None:
            raise EvaluationInvariantError("accepted preflight lacks an attack plan")
        if isinstance(admission.plan, EmptyAttackPlan):
            no_roll = request.schema_version == "engine-evaluation/49"
            if not no_roll and (
                empty_position_advantage_sight_values(
                    snapshot, admission.plan, request.creature_sight_facts
                )
                is None
            ):
                return _turn_result(
                    common,
                    _refuse("unsupported", "attack.sight", "empty aim requires exact sight facts"),
                )
            rng = request.rng_context.state.restore()
            computed = execute_empty_attack(
                snapshot,
                request.payload,
                admission.plan,
                rng,
                sight_facts=request.creature_sight_facts,
                loader=assets,
                no_roll=no_roll,
            )
            result = RuleEvaluationResult(
                **common,
                status="accepted",
                state_delta=attack_delta(snapshot, computed.candidate_state),
                proposed_events=computed.proposed_events,
                stage_facts=computed.stage_facts,
                rng_transition=RNGTransition.between(request.rng_context, rng),
                choice=None,
                error=None,
            )
            result.verify_request(request)
            return result
        if sight_rejection := _attack_sight_rejection(request, admission.plan, common):
            return sight_rejection
        if (
            request.schema_version == "engine-evaluation/49"
            and request.faerie_fire_visual_facts is None
        ):
            return _turn_result(
                common,
                _refuse("unsupported", "attack.visual_facts", "target visual facts are required"),
            )
        if request.schema_version == "engine-evaluation/49":
            sight = attack_sight_values(
                snapshot, admission.plan, request.creature_sight_facts, directional=True
            )
            assert sight is not None
            if failure := faerie_fire_binding_failure(request.faerie_fire_visual_facts, assets):
                return _turn_result(common, _refuse("unsupported", "attack.visual_facts", failure))
            try:
                faerie_fire_attack_sources(
                    request.faerie_fire_visual_facts,
                    target_id=admission.plan.target.entity_id,
                    attacker_sees_target=sight.attacker_sees_target,
                )
            except ValueError as error:
                return _turn_result(
                    common, _refuse("unsupported", "attack.visual_facts", str(error))
                )
        profile = admission.plan.effect_profile
        if profile == "haste" and request.schema_version not in {
            "engine-evaluation/30",
            "engine-evaluation/49",
        }:
            return _turn_result(
                common,
                _refuse("unsupported", "attack.haste", "Haste Attack requires evaluation/30"),
            )
        rng = request.rng_context.state.restore()
        computed = execute_attack(
            snapshot,
            request.payload,
            admission.plan,
            rng,
            loader=assets,
            before_hit=before_hit,
            sight_facts=request.creature_sight_facts,
            directional=request.schema_version == "engine-evaluation/49",
            visual_facts=request.faerie_fire_visual_facts,
        )
        after = computed.candidate_state
        if profile in {"held_target", "haste"} and any(
            actor.entity_id == admission.plan.target.entity_id and actor.hp_current == 0
            for actor in after.character_states
        ):
            # These effect profiles require living actors for later turn handling.
            return _turn_result(
                common,
                _refuse(
                    "unsupported",
                    "attack.effect_consequence",
                    "zero HP on a held target exceeds the supported Hold Person lifecycle"
                    if profile == "held_target"
                    else "zero HP exceeds the admitted Haste attack lifecycle",
                ),
            )
        from dnd5e_engine.evaluation_concentration import concentration_delta
        from dnd5e_engine.evaluation_haste import haste_delta
        from dnd5e_engine.evaluation_shield import shield_delta

        result = RuleEvaluationResult(
            **common,
            status="accepted",
            state_delta=haste_delta(snapshot, after, computed.follow_ups)
            if isinstance(computed, HasteAttackResult)
            else (
                shield_delta
                if profile == "shield"
                else concentration_delta
                if profile in {"concentration", "held_target"}
                else attack_delta
            )(snapshot, after),
            proposed_events=computed.proposed_events,
            stage_facts=computed.stage_facts,
            rng_transition=RNGTransition.between(request.rng_context, rng),
            choice=None,
            error=None,
            candidate_state=after
            if after.combat_state.dead_ids != snapshot.combat_state.dead_ids
            and derive_ended_reason(
                (),
                after.combat_state.party_ids,
                after.combat_state.encounter_ids,
                after.combat_state.dead_ids,
            )
            in {"victory", "defeat_tpk"}
            else None,
        )
        result.verify_request(request)
        return result
