"""Project combat closure and support the legacy combined closing Turn."""

import copy
from typing import Literal, TypedDict

from dnd5e_srd_data.loader import AssetLoader

from dnd5e_engine.evaluation_actor import combatant
from dnd5e_engine.evaluation_burning import burning_turn_input
from dnd5e_engine.evaluation_class_dependencies import operation_dependencies
from dnd5e_engine.evaluation_contracts import (
    CombatClosePayload,
    ProposedEvents,
    RuleError,
    RuleEvaluationRequest,
)
from dnd5e_engine.evaluation_death import death_consistency
from dnd5e_engine.evaluation_delta import CombatClose, HistoricalCombatOutcome, StateDelta
from dnd5e_engine.evaluation_preflight import template_support_failure
from dnd5e_engine.evaluation_projection import EvaluationInvariantError
from dnd5e_engine.evaluation_region_effect import supports_fixed_combat_regions
from dnd5e_engine.evaluation_rng import RNGTransition
from dnd5e_engine.evaluation_ruleset import verify_ruleset
from dnd5e_engine.evaluation_speed_effects import speed_effect_support_failure, without_speed_effect
from dnd5e_engine.evaluation_state import ClosureDeath, CombatSnapshot
from dnd5e_engine.evaluation_turn import evaluate_closing_turn
from dnd5e_engine.evaluation_world_effect import verify_duration_overlay_application
from dnd5e_engine.events import CombatEnded, RoundEnded
from dnd5e_engine.outcome import DeathRecord
from dnd5e_engine.outcome_rules import MechanicalOutcome, derive_ended_reason, project_outcome


class ClosureEvaluation(TypedDict):
    """Describe uncommitted combat closure fields returned to the evaluation envelope."""

    status: Literal["accepted", "rejected", "unsupported"]
    state_delta: StateDelta | None
    proposed_events: ProposedEvents
    rng_transition: RNGTransition | None
    choice: None
    error: RuleError | None


def _refuse(
    status: Literal["rejected", "unsupported"], code: str, reason: str
) -> ClosureEvaluation:
    """Build a refusal with no Delta, proposed events or RNG transition."""
    return dict(
        status=status,
        state_delta=None,
        proposed_events=(),
        rng_transition=None,
        choice=None,
        error=RuleError(code=code, reason=reason),
    )


def _legacy_closure_support_failure(snapshot: CombatSnapshot, loader: AssetLoader) -> str | None:
    """Check the legacy combined closing Turn's supported mechanics."""
    try:
        snapshot, _ = burning_turn_input(snapshot, loader)
        overlay_effects = tuple(
            effect
            for effect in snapshot.effect_states
            if effect.duration.until_long_rest or effect.duration.overlay_fixed
        )
        for effect in overlay_effects:
            verify_duration_overlay_application(effect, loader)
    except ValueError as exc:
        return str(exc)
    if snapshot.duration_clocks:
        if failure := speed_effect_support_failure(snapshot, loader):
            return failure
        snapshot = without_speed_effect(snapshot)
        overlay_effects = ()
    return operation_dependencies(
        snapshot,
        loader,
        reviewed_closure=snapshot.snapshot_schema_version == "engine-snapshot/20",
        reviewed_dying=True,
        reviewed_world_effects=bool(overlay_effects)
        and len(overlay_effects) == len(snapshot.effect_states),
        reviewed_region_conditions=supports_fixed_combat_regions(snapshot, loader),
        allow_authored_cover=True,
    ) or template_support_failure(snapshot, loader)


def evaluate_closure(
    request: RuleEvaluationRequest,
    loader: AssetLoader,
    *,
    resolved_reason: MechanicalOutcome | Literal["forced"] | None = None,
) -> ClosureEvaluation:
    """Validate and project final combat consequences from the fixed request.

    The legacy path settles an eligible closing Turn and includes the phase
    effects and RNG in the uncommitted proposal. When the trusted host supplies
    resolved_reason, the host owns TurnEnd and RoundEnd. RE projects the resolved
    outcome from the supplied post-phase death, HP, reward and resource facts.
    Active effects stay with their owners and do not affect that projection.
    """
    if resolved_reason is not None:
        request = RuleEvaluationRequest.model_validate(copy.deepcopy(request))
        verify_ruleset(request.ruleset_binding, loader)
        if request.operation_kind != "combat.close" or not isinstance(
            request.payload, CombatClosePayload
        ):
            raise EvaluationInvariantError("resolved closure requires a close operation")
        if resolved_reason not in ("victory", "defeat_tpk", "forced"):
            raise ValueError("unknown resolved combat closure reason")
    snapshot = request.state_snapshot
    if not isinstance(snapshot, CombatSnapshot):
        raise EvaluationInvariantError("closure requires a combat snapshot")
    state = snapshot.combat_state
    if request.actor_id not in state.initiative_ids:
        return _refuse("rejected", "actor_invalid", "closure actor is absent from the roster")
    if state.ended:
        return _refuse("rejected", "combat_ended", "combat has already ended")
    if resolved_reason is None and (failure := _legacy_closure_support_failure(snapshot, loader)):
        return _refuse("unsupported", "closure.capability", failure)
    failure = death_consistency(snapshot, allow_dying=True)
    if failure:
        return _refuse("unsupported", "closure.death_state", failure)
    if not state.party_ids or not state.encounter_ids:
        return _refuse("rejected", "closure.nonterminal", "both combat sides must be nonempty")
    if not set(state.expended_resources) <= state.party_ids or any(
        not resource or count < 0
        for resources in state.expended_resources.values()
        for resource, count in resources.items()
    ):
        return _refuse("unsupported", "closure.resources", "resource ledger is not representable")
    turn_delta = StateDelta(operations=(), expected_world_version=snapshot.world_version)
    turn_events: ProposedEvents = ()
    rng_transition = RNGTransition(
        stream_id=request.rng_context.stream_id,
        input_version=request.rng_context.version,
        input_state=request.rng_context.state,
        next_state=request.rng_context.state,
        state_changed=False,
    )
    active = state.initiative_ids[state.current_turn_index]
    if (
        resolved_reason is None
        and active not in state.dead_ids
        and state.last_ended_turn != (state.round_number, active)
    ):
        turn = evaluate_closing_turn(
            snapshot,
            schema_version=request.schema_version,
            rng_context=request.rng_context,
            loader=loader,
        )
        phase = turn.evaluation
        if phase["status"] != "accepted":
            error = phase["error"]
            if error is None:
                raise EvaluationInvariantError("closing turn did not return a supported result")
            return _refuse("unsupported", "closure.capability", error.reason)
        if (
            turn.candidate_state is None
            or phase["state_delta"] is None
            or phase["rng_transition"] is None
        ):
            raise EvaluationInvariantError("accepted closing turn omitted its candidate or Delta")
        snapshot = turn.candidate_state
        state = snapshot.combat_state
        turn_delta = phase["state_delta"]
        turn_events = phase["proposed_events"]
        rng_transition = phase["rng_transition"]
    actors = [combatant(a) for a in snapshot.character_states] if resolved_reason is None else []
    reason = resolved_reason or derive_ended_reason(
        actors, state.party_ids, state.encounter_ids, state.dead_ids
    )
    configured = request.configured_close if reason == "forced" else None
    if reason == "flee" or (reason == "forced" and configured is None):
        return _refuse("rejected", "closure.nonterminal", "combat is not a victory or TPK")
    outcome = project_outcome(
        combat_id=state.combat_id,
        actors=actors,
        party_ids=state.party_ids,
        encounter_ids=state.encounter_ids,
        dead_ids=state.dead_ids,
        hp={a.entity_id: a.hp_current for a in snapshot.character_states},
        temp_hp={a.entity_id: a.temp_hp for a in snapshot.character_states},
        vanishing_temp_hp=set(),
        xp_values=state.xp_value_by_entity,
        deaths=[DeathRecord.model_validate(d.model_dump()) for d in state.deaths_recorded],
        expended_resources=state.expended_resources,
        resolved_reason=reason,
    )
    # Fail closed if the shared projector later gains another consequence.
    if set(type(outcome).model_fields) != {
        "handle_id",
        "ended_reason",
        "deaths",
        "residual_hp",
        "residual_temp_hp",
        "xp_awarded",
        "expended_resources",
        "loot_drops",
    }:
        raise EvaluationInvariantError("unrepresented combat outcome field")
    if outcome.loot_drops:
        return _refuse("unsupported", "closure.loot", "loot requires an inventory delta")
    if outcome.ended_reason != reason:
        raise EvaluationInvariantError("closure projector changed the resolved reason")
    closure = CombatClose(
        kind="combat.close",
        combat_id=state.combat_id,
        expected_ended=False,
        ended=True,
        reason=reason,
        condition_id=configured.condition_id if configured is not None else None,
        xp_increments=outcome.xp_awarded if configured is None else {},
        historical=HistoricalCombatOutcome(
            deaths=tuple(ClosureDeath.model_validate(r.model_dump()) for r in outcome.deaths),
            residual_hp=outcome.residual_hp,
            residual_temp_hp=outcome.residual_temp_hp,
            expended_resources=outcome.expended_resources,
            loot_drops=(),
        ),
    )
    return dict(
        status="accepted",
        state_delta=turn_delta.model_copy(update={"operations": (*turn_delta.operations, closure)}),
        proposed_events=(
            *turn_events,
            *((RoundEnded(round_number=state.round_number),) if resolved_reason is None else ()),
            CombatEnded(
                reason=reason,
                condition_id=configured.condition_id if configured is not None else None,
            ),
        ),
        rng_transition=rng_transition,
        choice=None,
        error=None,
    )
