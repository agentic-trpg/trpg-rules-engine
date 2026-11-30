"""Evaluate bounded combat phase transitions using supplied facts."""

import copy
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Literal, NotRequired, TypedDict

from dnd5e_srd_data.loader import AssetLoader

from dnd5e_engine.effect_identity import effect_identity
from dnd5e_engine.evaluation_burning import (
    BURNING_EFFECT_ID,
    apply_burning_turn_start,
    burning_turn_input,
)
from dnd5e_engine.evaluation_class_dependencies import operation_dependencies
from dnd5e_engine.evaluation_computation import (
    CombatComputation,
    CombatComputationResult,
    TurnNoProgressError,
)
from dnd5e_engine.evaluation_contracts import (
    CombatIntentPayload,
    EvaluationVersion,
    MultiSpellWillingnessChoice,
    ProposedEvents,
    RuleError,
    RuleEvaluationRequest,
    SpellWillingnessChoice,
)
from dnd5e_engine.evaluation_delta import StateDelta
from dnd5e_engine.evaluation_effects import EffectState
from dnd5e_engine.evaluation_preflight import template_support_failure
from dnd5e_engine.evaluation_projection import EvaluationInvariantError, attack_delta
from dnd5e_engine.evaluation_rng import RNGContext, RNGTransition
from dnd5e_engine.evaluation_ruleset import RulesetBinding, verify_ruleset
from dnd5e_engine.evaluation_speed_effects import (
    SpeedEffectComputation,
    has_speed_effects,
    speed_effect_delta,
    speed_effect_support_failure,
    without_speed_effect,
)
from dnd5e_engine.evaluation_stages import EventStageFacts
from dnd5e_engine.evaluation_state import CombatSnapshot
from dnd5e_engine.events import IntentSubmitted


class TurnEvaluation(TypedDict):
    """Describe uncommitted fields shared by turn and other operation evaluators."""

    status: Literal["accepted", "rejected", "unsupported", "needs_choice"]
    state_delta: StateDelta | None
    proposed_events: ProposedEvents
    rng_transition: RNGTransition | None
    choice: SpellWillingnessChoice | MultiSpellWillingnessChoice | None
    error: RuleError | None
    stage_facts: NotRequired[EventStageFacts]
    candidate_state: NotRequired[CombatSnapshot | None]


@dataclass(frozen=True)
class TurnPhaseEvaluation:
    """The guarded turn proposal and its uncommitted encounter candidate."""

    evaluation: TurnEvaluation
    candidate_state: CombatSnapshot | None


def _refuse(status: Literal["rejected", "unsupported"], code: str, reason: str) -> TurnEvaluation:
    """Build a refusal with no Delta, proposed events or RNG transition."""
    return dict(
        status=status,
        state_delta=None,
        proposed_events=(),
        rng_transition=None,
        choice=None,
        error=RuleError(code=code, reason=reason),
    )


def evaluate_turn(request: RuleEvaluationRequest, loader: AssetLoader) -> TurnEvaluation:
    """Evaluate an explicit Pass and return the ordered, uncommitted handoff."""
    return evaluate_turn_candidate(request, loader).evaluation


def evaluate_turn_candidate(
    request: RuleEvaluationRequest, loader: AssetLoader
) -> TurnPhaseEvaluation:
    """Return the same Pass proposal with its detached post-handoff candidate."""
    try:
        result = _evaluate_turn(request, loader)
        return (
            result if isinstance(result, TurnPhaseEvaluation) else TurnPhaseEvaluation(result, None)
        )
    except TurnNoProgressError as exc:
        return TurnPhaseEvaluation(_refuse("unsupported", "turn.no_progress", str(exc)), None)


def evaluate_opening_turn(
    snapshot: CombatSnapshot,
    *,
    schema_version: EvaluationVersion,
    ruleset_binding: RulesetBinding,
    rng_context: RNGContext,
    loader: AssetLoader,
) -> TurnPhaseEvaluation:
    """Resolve actual entry from a trusted fresh candidate with fixed effect and RNG facts.

    The host owns authorization and candidate adoption. Round 1 starts on serial 1.
    If the entrant cannot act, the ordinary handoff resolves the applicable exit
    phase and successors within the same isolated evaluation.
    """
    snapshot = CombatSnapshot.model_validate(copy.deepcopy(snapshot))
    verify_ruleset(ruleset_binding, loader)
    state = snapshot.combat_state
    actor_id = state.initiative_ids[0]
    if (
        state.ended
        or state.round_number != 1
        or state.turn_serial != 1
        or state.current_turn_index != 0
        or state.last_ended_turn is not None
        or state.departed_actor_id is not None
        or actor_id in state.dead_ids
        or any(clock.last_consumed_turn_serial is not None for clock in snapshot.duration_clocks)
        or not next(
            actor.is_alive for actor in snapshot.character_states if actor.entity_id == actor_id
        )
    ):
        return TurnPhaseEvaluation(
            _refuse("rejected", "turn.opening_state", "opening requires a fresh living entry"),
            None,
        )
    try:
        result = _evaluate_turn_phases(
            snapshot, actor_id, schema_version, rng_context, loader, phase="opening"
        )
    except TurnNoProgressError as exc:
        return TurnPhaseEvaluation(_refuse("unsupported", "turn.no_progress", str(exc)), None)
    return result if isinstance(result, TurnPhaseEvaluation) else TurnPhaseEvaluation(result, None)


def evaluate_closing_turn(
    snapshot: CombatSnapshot,
    *,
    schema_version: EvaluationVersion,
    rng_context: RNGContext,
    loader: AssetLoader,
) -> TurnPhaseEvaluation:
    """Settle the entered turn before closure with the caller's fixed snapshot and RNG.

    The closure caller provides authorization and verifies the ruleset binding.
    The initiative-selected actor owns this boundary even when a different actor
    requests closure. An already settled boundary contributes no changes or draws.
    """
    state = snapshot.combat_state
    actor_id = state.initiative_ids[state.current_turn_index]
    if state.ended:
        return TurnPhaseEvaluation(_refuse("rejected", "combat_ended", "combat has ended"), None)
    if state.last_ended_turn == (state.round_number, actor_id):
        return TurnPhaseEvaluation(
            TurnEvaluation(
                status="accepted",
                state_delta=StateDelta(
                    operations=(), expected_world_version=snapshot.world_version
                ),
                proposed_events=(),
                rng_transition=RNGTransition(
                    stream_id=rng_context.stream_id,
                    input_version=rng_context.version,
                    input_state=rng_context.state,
                    next_state=rng_context.state,
                    state_changed=False,
                ),
                choice=None,
                error=None,
            ),
            snapshot,
        )
    result = _evaluate_turn_phases(
        snapshot, actor_id, schema_version, rng_context, loader, phase="ending"
    )
    return result if isinstance(result, TurnPhaseEvaluation) else TurnPhaseEvaluation(result, None)


def _evaluate_turn(
    request: RuleEvaluationRequest, loader: AssetLoader
) -> TurnEvaluation | TurnPhaseEvaluation:
    """Check the dependency profile, then advance the turn in isolation."""
    snapshot, intent = request.state_snapshot, request.payload
    if not isinstance(snapshot, CombatSnapshot) or not isinstance(intent, CombatIntentPayload):
        raise EvaluationInvariantError("turn evaluation requires a combat intent")
    basic = CombatIntentPayload(intent_type="pass", source_id=intent.source_id)
    if intent != basic:
        return _refuse("unsupported", "turn.intent", "End Turn accepts only explicit plain Pass")
    state = snapshot.combat_state
    if state.ended:
        return _refuse("rejected", "combat_ended", "combat has ended")
    if request.actor_id not in state.initiative_ids:
        return _refuse("rejected", "actor_invalid", "actor is absent from initiative")
    if request.actor_id != state.initiative_ids[state.current_turn_index]:
        return _refuse("rejected", "not_actor_turn", "actor does not own this turn")
    if request.actor_id in state.dead_ids:
        return _refuse("rejected", "actor_incapacitated", "recorded dead actors have no turn")
    if state.last_ended_turn == (state.round_number, request.actor_id):
        return _refuse("rejected", "turn.already_ended", "current turn has already ended")
    return _evaluate_turn_phases(
        snapshot, request.actor_id, request.schema_version, request.rng_context, loader
    )


def _run_phases(
    computation: CombatComputation,
    actor_id: str,
    phase: Literal["opening", "pass", "ending"],
    start_effect: Callable[[CombatComputation, str], None] | None,
    *,
    complete_profile: bool = True,
) -> None:
    """Execute the selected boundary and record complete stages for supported profiles."""
    if phase == "ending":
        computation.end_current_turn(actor_id)
        return
    if complete_profile:
        computation.enable_stages()
    else:
        computation.stage_reason = "complex_effects_or_reactions"
    if phase == "opening":
        computation.open_first_turn(actor_id, start_effect=start_effect)
    else:
        computation.emit(IntentSubmitted(actor_id=actor_id, intent_type="pass"))
        computation.finish_turn(actor_id, start_effect=start_effect)


def _evaluate_turn_phases(
    snapshot: CombatSnapshot,
    actor_id: str,
    schema_version: EvaluationVersion,
    rng_context: RNGContext,
    loader: AssetLoader,
    *,
    phase: Literal["opening", "pass", "ending"] = "pass",
) -> TurnEvaluation | TurnPhaseEvaluation:
    """Select the supported effect graph and fold actual phases into its candidate."""
    # Lazy import keeps the shared R15 Save core independent of turn dispatch.
    from dnd5e_engine.evaluation_concentration import concentration_delta
    from dnd5e_engine.evaluation_effect_turn import (
        EffectTurnComputation,
        effect_turn_delta,
        effect_turn_support_failure,
    )
    from dnd5e_engine.evaluation_haste import (
        HasteComputation,
        has_haste_effects,
        haste_delta,
        haste_support_failure,
    )
    from dnd5e_engine.evaluation_hold_poison_turn import (
        HoldPoisonTurnComputation,
        hold_poison_delta,
        hold_poison_source,
        hold_poison_support_failure,
    )
    from dnd5e_engine.evaluation_hold_turn import HoldTurnComputation, hold_turn_support_failure
    from dnd5e_engine.evaluation_movement import timed_walk_bonuses
    from dnd5e_engine.evaluation_opportunity import opportunity_dependencies
    from dnd5e_engine.evaluation_region_effect import supports_fixed_combat_regions
    from dnd5e_engine.evaluation_shield import (
        ShieldComputation,
        has_shield,
        shield_delta,
        shield_support_failure,
    )

    source_snapshot = snapshot
    state = snapshot.combat_state
    try:
        snapshot, burning = burning_turn_input(snapshot, loader)
    except ValueError as exc:
        return _refuse("unsupported", "turn.burning", str(exc))
    converted_speed = bool(snapshot.duration_clocks)
    if converted_speed and (failure := speed_effect_support_failure(snapshot, loader)):
        return _refuse("unsupported", "turn.capability", failure)
    start_effect = partial(apply_burning_turn_start, burning, loader) if burning else None
    selected_burning = {effect_identity(app.effect): app for app in burning.values()}
    all_burning = {
        effect_identity(effect)
        for effect in source_snapshot.effect_states
        if effect.id == BURNING_EFFECT_ID
    }

    def accepted(
        computation: CombatComputation,
        state_delta: StateDelta,
        *,
        result: CombatComputationResult,
    ) -> TurnPhaseEvaluation:
        """Return the guarded proposal and restore separately dispatched input effects."""
        candidate = result.candidate_state
        if burning and computation.snapshot is not source_snapshot:
            retained = candidate.effect_states
            retained_ids = {effect_identity(effect) for effect in retained}
            positions: list[list[EffectState]] = [[] for _ in range(len(retained) + 1)]
            prior_retained = 0
            for effect in source_snapshot.effect_states:
                identity = effect_identity(effect)
                if identity in all_burning:
                    positions[prior_retained].append(effect)
                elif identity in retained_ids:
                    prior_retained += 1
            restored = []
            for index, effect in enumerate(retained):
                restored.extend(positions[index])
                restored.append(effect)
            restored.extend(positions[-1])
            candidate = candidate.model_copy(update={"effect_states": tuple(restored)})
        return TurnPhaseEvaluation(
            TurnEvaluation(
                status="accepted",
                state_delta=state_delta,
                proposed_events=result.proposed_events,
                rng_transition=RNGTransition.between(rng_context, computation.rng),
                choice=None,
                error=None,
                stage_facts=result.stage_facts,
            ),
            candidate,
        )

    haste_effect = has_haste_effects(snapshot)
    shield_effect = has_shield(snapshot)
    if haste_effect:
        if schema_version != "engine-evaluation/30":
            return _refuse("unsupported", "turn.haste", "Haste turns require evaluation/30")
        if failure := haste_support_failure(snapshot, loader):
            return _refuse("unsupported", "turn.haste", failure)
        rng = rng_context.state.restore()
        haste = HasteComputation(snapshot, rng)
        _run_phases(haste, actor_id, phase, start_effect)
        computed = haste.result()
        # RUO-45-F2: closure cannot yet adopt a surviving Lethargy graph.
        if (
            burning
            and computed.candidate_state.effect_states
            and haste.state.dead_ids != state.dead_ids
            and haste.has_terminal_outcome()
        ):
            return _refuse(
                "unsupported",
                "turn.burning_closure",
                "RUO-45-F2: terminal Burning requires supported closure of outstanding Lethargy",
            )
        return accepted(
            haste,
            haste_delta(snapshot, computed.candidate_state, haste.follow_ups),
            result=computed,
        )

    if shield_effect:
        failure = shield_support_failure(snapshot, loader, turn=True) or template_support_failure(
            snapshot, loader
        )
        if failure:
            return _refuse("unsupported", "turn.shield", failure)
        rng = rng_context.state.restore()
        shield = ShieldComputation(source_snapshot, rng, loader, burning_sources=burning)
        _run_phases(shield, actor_id, phase, None)
        computed = shield.result()
        without_burning, _ = burning_turn_input(computed.candidate_state, loader)
        return accepted(shield, shield_delta(snapshot, without_burning), result=computed)

    _, reaction_failure = opportunity_dependencies(snapshot, loader)
    if reaction_failure:
        return _refuse("unsupported", "turn.reaction", reaction_failure)
    speed_effect = converted_speed or has_speed_effects(snapshot)
    if (
        speed_effect
        and not converted_speed
        and (failure := speed_effect_support_failure(snapshot, loader))
    ):
        return _refuse("unsupported", "turn.capability", failure)
    dependencies = without_speed_effect(snapshot) if speed_effect else snapshot
    passive_walk_bonuses = None
    if phase != "pass" and not speed_effect and snapshot.effect_states:
        try:
            passive_walk_bonuses = timed_walk_bonuses(snapshot)
        except ValueError:
            pass  # Lifecycle effect graphs use their own admission below.
        else:
            dependencies = snapshot.model_copy(update={"effect_states": ()})
    reviewed_regions = supports_fixed_combat_regions(snapshot, loader)
    has_effect = bool(dependencies.effect_states) and not reviewed_regions
    has_concentration = bool(state.concentration_chain)
    hold_poison = hold_poison_source(snapshot) is not None
    failure = (
        hold_poison_support_failure(snapshot, loader)
        if hold_poison
        else hold_turn_support_failure(snapshot, loader)
        if has_concentration
        else effect_turn_support_failure(snapshot, loader)
        if has_effect
        else operation_dependencies(
            dependencies,
            loader,
            turn_lifecycle=True,
            movement=True,
            allow_authored_cover=True,
            reviewed_reactions=bool(state.pending_reactions),
            attack=bool(state.pending_reactions),
            equipped=True,
            reviewed_sap=not bool(state.pending_reactions),
            reviewed_fear_presence=True,
            reviewed_turn_incapacity=True,
            allow_stowed_healing_potions=not (state.pending_reactions or state.sap_marks),
            reviewed_class_lifecycle=not (state.pending_reactions or state.sap_marks),
            reviewed_region_conditions=reviewed_regions,
        )
        or template_support_failure(snapshot, loader)
    )
    if failure:
        return _refuse("unsupported", "turn.capability", failure)
    rng = rng_context.state.restore()
    computation_type = (
        HoldPoisonTurnComputation
        if hold_poison
        else HoldTurnComputation
        if has_concentration
        else EffectTurnComputation
        if has_effect
        else SpeedEffectComputation
        if speed_effect
        else CombatComputation
    )
    computation = (
        CombatComputation(snapshot, rng, passive_walk_bonuses=passive_walk_bonuses)
        if computation_type is CombatComputation
        else SpeedEffectComputation(
            snapshot,
            rng,
            boundary_effect_order=tuple(
                selected_burning.get(identity, identity)
                for effect in source_snapshot.effect_states
                if (identity := effect_identity(effect)) not in all_burning
                or identity in selected_burning
            ),
        )
        if computation_type is SpeedEffectComputation and burning
        else computation_type(snapshot, rng)
    )
    _run_phases(computation, actor_id, phase, start_effect, complete_profile=not burning)
    computed = computation.result()
    after = computed.candidate_state
    return accepted(
        computation,
        (
            hold_poison_delta
            if hold_poison
            else concentration_delta
            if has_concentration
            else effect_turn_delta
            if has_effect
            else speed_effect_delta
            if speed_effect
            else attack_delta
        )(snapshot, after),
        result=computed,
    )
