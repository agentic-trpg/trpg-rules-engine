"""Bounded, RNG-free closure using the shared value-only outcome rules."""

from typing import Literal, TypedDict

from dnd5e_srd_data.loader import AssetLoader

from dnd5e_engine.evaluation_actor import combatant
from dnd5e_engine.evaluation_burning import burning_turn_input
from dnd5e_engine.evaluation_class_dependencies import operation_dependencies
from dnd5e_engine.evaluation_contracts import RuleError, RuleEvaluationRequest
from dnd5e_engine.evaluation_death import death_consistency
from dnd5e_engine.evaluation_delta import CombatClose, HistoricalCombatOutcome, StateDelta
from dnd5e_engine.evaluation_preflight import template_support_failure
from dnd5e_engine.evaluation_projection import EvaluationInvariantError
from dnd5e_engine.evaluation_region_effect import supports_fixed_combat_regions
from dnd5e_engine.evaluation_rng import RNGTransition
from dnd5e_engine.evaluation_state import ClosureDeath, CombatSnapshot
from dnd5e_engine.evaluation_world_effect import verify_duration_overlay_application
from dnd5e_engine.events import CombatEnded, RoundEnded
from dnd5e_engine.outcome import DeathRecord
from dnd5e_engine.outcome_rules import derive_ended_reason, project_outcome


class ClosureEvaluation(TypedDict):
    """Describe uncommitted combat closure fields returned to the evaluation envelope."""

    status: Literal["accepted", "rejected", "unsupported"]
    state_delta: StateDelta | None
    proposed_events: tuple[RoundEnded, CombatEnded] | tuple[()]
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


def evaluate_closure(request: RuleEvaluationRequest, loader: AssetLoader) -> ClosureEvaluation:
    """Validate terminal combat and propose a supported victory or TPK closure.

    Check roster, dependency/life consistency and representable resource ledgers,
    derive the final outcome and return guarded closure changes. Close the snapshot's
    current round before the combat-ended event, with no turn advance or RNG draw.
    Nonterminal or unsupported inputs return refusal. The outcome does not itself
    update authoritative host character, world or encounter records. A living zero-HP
    Character may be unstable or stable; only recorded deaths count toward party defeat.
    """
    snapshot = request.state_snapshot
    if not isinstance(snapshot, CombatSnapshot):
        raise EvaluationInvariantError("closure requires a combat snapshot")
    state = snapshot.combat_state
    if request.actor_id not in state.initiative_ids:
        return _refuse("rejected", "actor_invalid", "closure actor is absent from the roster")
    if state.ended:
        return _refuse("rejected", "combat_ended", "combat has already ended")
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
        return _refuse("unsupported", "closure.capability", str(exc))
    failure = operation_dependencies(
        snapshot,
        loader,
        reviewed_closure=snapshot.snapshot_schema_version == "engine-snapshot/20",
        reviewed_dying=True,
        reviewed_world_effects=bool(overlay_effects)
        and len(overlay_effects) == len(snapshot.effect_states),
        reviewed_region_conditions=supports_fixed_combat_regions(snapshot, loader),
    ) or template_support_failure(snapshot, loader)
    if failure:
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
    actors = [combatant(a) for a in snapshot.character_states]
    reason = derive_ended_reason(actors, state.party_ids, state.encounter_ids, state.dead_ids)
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
        raise EvaluationInvariantError("closure projector changed its derived reason")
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
        state_delta=StateDelta(
            operations=(closure,),
            expected_world_version=snapshot.world_version,
        ),
        proposed_events=(
            RoundEnded(round_number=state.round_number),
            CombatEnded(
                reason=reason,
                condition_id=configured.condition_id if configured is not None else None,
            ),
        ),
        rng_transition=RNGTransition(
            stream_id=request.rng_context.stream_id,
            input_version=request.rng_context.version,
            input_state=request.rng_context.state,
            next_state=request.rng_context.state,
            state_changed=False,
        ),
        choice=None,
        error=None,
    )
