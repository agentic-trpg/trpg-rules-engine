"""One admitted attack computation. No handles, live combat, registry or hooks.

Only actor updates, typed combat-field updates and a short event buffer live here.
The immutable input supplies all other facts. Admission excludes lifecycle systems
that this vertical slice cannot yet execute; this is not a general combat runtime.
"""

import random
from collections.abc import Callable, Collection
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Literal

from dnd5e_srd_data.loader import AssetLoader
from dnd5e_srd_data.schema.item import Weapon

from dnd5e_engine import attack_rules
from dnd5e_engine.action_policy import grant_payment_for_effect
from dnd5e_engine.activities.attack import (
    _attack_roll_flat_bonus,
    _governing_ability,
    _target_effective_ac,
    _weapon_heavy_disadvantage,
    sourced_attack_bonus_terms,
)
from dnd5e_engine.activities.build_context import build_activity_context
from dnd5e_engine.activities.context import (
    ActivityResolutionContext,
    AttackHitContext,
    DamageInstanceContext,
)
from dnd5e_engine.activities.d20 import (
    AdvantageSources,
    ExtraDieGroup,
    attack_dice_fact_check,
    attack_hit_fact_check,
    exact_attack_odds,
    parse_signed_extra_dice,
    resolve_attack_hit,
    resolve_mode,
    roll_attack_dice,
)
from dnd5e_engine.activities.resolver import resolve_activity
from dnd5e_engine.attack_advantage import (
    AttackSightValues,
    attack_advantage_fact_needs,
    attack_advantage_sight_values,
    attack_advantage_sources,
    attack_monster_trait_facts,
    empty_position_advantage_sight_values,
    empty_position_advantage_sources,
    faerie_fire_attack_sources,
    faerie_fire_binding_failure,
)
from dnd5e_engine.evaluation_check_facts import (
    AttackVisualEffectFact,
    CreatureSightFact,
    CreatureSightNeed,
)
from dnd5e_engine.evaluation_computation import CombatComputation as _AttackComputation
from dnd5e_engine.evaluation_computation import CombatComputationResult
from dnd5e_engine.evaluation_contracts import CombatIntentPayload, RuleEvaluationRequest
from dnd5e_engine.evaluation_equipment_dependencies import snapshot_equipment_kind_failure
from dnd5e_engine.evaluation_haste_delta import EffectFollowUpCreate
from dnd5e_engine.evaluation_opportunity import ordinary_attack_opportunity_failure
from dnd5e_engine.evaluation_preflight import (
    AttackAdmission,
    AttackPlan,
    EmptyAttackPlan,
    prepare_attack,
)
from dnd5e_engine.evaluation_ruleset import verify_ruleset
from dnd5e_engine.evaluation_saves import project_save_bonus_dice
from dnd5e_engine.evaluation_state import CombatSnapshot
from dnd5e_engine.events import (
    AdvantageMode,
    AdvantageSource,
    AttackMissedPosition,
    CombatEvent,
    IntentSubmitted,
    RollD20Detail,
    RollDetail,
    RollDieModifier,
    RollFixedModifier,
)
from dnd5e_engine.lib_loader import scoped_lib_loader
from dnd5e_engine.movement import project_speeds
from dnd5e_engine.rules.conditions import (
    active_condition_names,
    conditions_auto_crit_within_5ft,
    d20_test_penalty,
    exhaustion_level_of,
)
from dnd5e_engine.sap_rules import apply_sap, consume_sap
from dnd5e_engine.turn_rules import (
    ordinary_action_payment,
    record_budget_changes,
    spend_attack_budget,
)
from dnd5e_engine.types.combat import Combatant


def attack_sight_needs(
    snapshot: CombatSnapshot, plan: AttackPlan, *, directional: bool = False
) -> tuple[CreatureSightNeed, ...]:
    """Declare directional attack sight and contextual fear/adjacency pairs."""
    needs = attack_advantage_fact_needs(snapshot, plan)
    return needs if directional else needs[2:]


def attack_sight_values(
    snapshot: CombatSnapshot,
    plan: AttackPlan,
    facts: tuple[CreatureSightFact, ...],
    *,
    directional: bool = False,
) -> AttackSightValues | None:
    """Resolve each existential sight rule before payment or RNG.

    A proven visible pair suffices within its rule group. Otherwise every
    relevant pair must be explicitly false; an absent pair remains unknown.
    """
    if not directional:
        directional_needs = attack_advantage_fact_needs(snapshot, plan)[:2]
        supplied = {fact.need for fact in facts}
        facts += tuple(
            CreatureSightFact(need=need, visible=True)
            for need in directional_needs
            if need not in supplied
        )
    return attack_advantage_sight_values(snapshot, plan, facts)


@dataclass(frozen=True)
class AttackStageFactNeeds:
    """One preparation's missing fixed-position and directional World facts."""

    position_ids: tuple[str, ...] = ()
    sight: tuple[CreatureSightNeed, ...] = ()
    visual_target_id: str | None = None


@dataclass(frozen=True)
class AttackDiceStage:
    """Carry the target stage's dice mode and both sets of rule sources."""

    status: Literal["known", "unknown", "not_required", "unavailable"]
    mode: AdvantageMode | None = None
    advantage_sources: tuple[AdvantageSource, ...] = ()
    disadvantage_sources: tuple[AdvantageSource, ...] = ()
    fact_needs: AttackStageFactNeeds = AttackStageFactNeeds()


@dataclass(frozen=True)
class AttackResolutionFactNeeds:
    """Name missing facts for the two checks after target and gate admission.

    Actor effects can supply signed attack dice or a fixed attack modifier;
    target effects can change AC or critical conditions. An empty covered
    owner is a known empty list, whereas an uncovered owner needs a read.
    Character, weapon and activity values in a current admitted plan come
    from the fixed Snapshot and bound loader rather than a second lookup.
    """

    dice_mode_target_id: str | None = None
    dice_effect_owner_ids: tuple[str, ...] = ()
    hit_effect_owner_ids: tuple[str, ...] = ()


def attack_resolution_fact_needs(
    snapshot: CombatSnapshot,
    plan: AttackPlan | EmptyAttackPlan,
    dice_stage: AttackDiceStage | None,
    *,
    covered_effect_owner_ids: frozenset[str],
    gate_can_continue: bool,
) -> AttackResolutionFactNeeds:
    """Declare exact missing 104 inputs without rolling or projecting effects.

    The caller supplies coverage from its current, version-consistent fact
    range. It must recheck that coverage if the candidate changes. The plan
    is the still-valid 102 result and ``gate_can_continue`` is 103's result.
    A legal empty position and a stopped gate never ask for dice or hit facts.
    """
    if not gate_can_continue or isinstance(plan, EmptyAttackPlan):
        return AttackResolutionFactNeeds()
    actor_id, target_id = plan.actor.entity_id, plan.target.entity_id
    present = {actor.entity_id for actor in snapshot.character_states}
    if actor_id not in present or target_id not in present:
        raise ValueError("admitted attack plan does not match current snapshot")
    if dice_stage is not None and dice_stage.status in {"not_required", "unavailable"}:
        raise ValueError("actual target requires an available attack dice stage")
    actor_effects_missing = actor_id not in covered_effect_owner_ids
    target_effects_missing = target_id not in covered_effect_owner_ids
    return AttackResolutionFactNeeds(
        dice_mode_target_id=(
            target_id if dice_stage is None or dice_stage.status != "known" else None
        ),
        dice_effect_owner_ids=(actor_id,) if actor_effects_missing else (),
        hit_effect_owner_ids=tuple(
            entity_id
            for entity_id, missing in (
                (actor_id, actor_effects_missing),
                (target_id, target_effects_missing),
            )
            if missing
        ),
    )


def _attack_dice_sources_for_plan(
    snapshot: CombatSnapshot,
    intent: CombatIntentPayload,
    plan: AttackPlan,
    sight_facts: tuple[CreatureSightFact, ...],
    *,
    directional: bool,
    loader: AssetLoader | None,
    visual_facts: tuple[AttackVisualEffectFact, ...] | None,
) -> AdvantageSources | None:
    """Use the current attack source rules without consuming RNG or calculating hit odds."""
    if attack_sight_values(snapshot, plan, sight_facts, directional=directional) is None:
        return None
    if directional and visual_facts is None:
        return None
    actor, target = plan.actor, plan.target
    ctx = _attack_context(
        snapshot,
        intent,
        plan,
        actor,
        plan.participants,
        _NoDiceRandom(),
        lambda event: None,
        lambda creature: (
            project_speeds(
                creature.base_speed,
                creature.movement_modes,
                condition_names=active_condition_names(creature.conditions),
                exhaustion_level=exhaustion_level_of(creature.conditions),
            ).walk
        ),
        sight_facts,
        directional=directional,
        loader=loader,
        visual_facts=visual_facts,
    )
    return attack_advantage_sources(
        plan.activity,
        ctx,
        target,
        plan.weapon,
        distance_ft=plan.distance_ft,
        target_conditions=ctx.target_conditions.get(target.entity_id, []),
        governing_ability=_governing_ability(plan.activity, ctx, plan.weapon),
        heavy_disadvantage=_weapon_heavy_disadvantage(plan.weapon, actor),
    )


def prepare_attack_dice_stage(
    snapshot: CombatSnapshot,
    intent: CombatIntentPayload,
    admission: AttackAdmission,
    sight_facts: tuple[CreatureSightFact, ...] = (),
    *,
    directional: bool = True,
    loader: AssetLoader | None = None,
    visual_facts: tuple[AttackVisualEffectFact, ...] | None = None,
) -> AttackDiceStage:
    """Check actual-target facts and retain the bound attack source calculation.

    A known empty aim needs no attack dice facts. The current source set uses
    the existing executable attack rules; RUO-106 can extend that shared rule.
    """
    if admission.status != "accepted" or admission.plan is None:
        return AttackDiceStage(status="unavailable")
    plan = admission.plan
    if isinstance(plan, EmptyAttackPlan):
        return AttackDiceStage(status="not_required")
    needs = _plan_fact_needs(
        snapshot,
        plan,
        sight_facts=sight_facts,
        visual_facts=visual_facts,
        directional=directional,
    )
    if needs.sight or needs.visual_target_id is not None:
        return AttackDiceStage(status="unknown", fact_needs=needs)
    sources = _attack_dice_sources_for_plan(
        snapshot,
        intent,
        plan,
        sight_facts,
        directional=directional,
        loader=loader,
        visual_facts=visual_facts,
    )
    if sources is None:
        return AttackDiceStage(status="unknown")
    return AttackDiceStage(
        status="known",
        mode=resolve_mode(sources),
        advantage_sources=sources.advantage,
        disadvantage_sources=sources.disadvantage,
    )


def _plan_fact_needs(
    snapshot: CombatSnapshot,
    plan: AttackPlan | EmptyAttackPlan,
    *,
    sight_facts: tuple[CreatureSightFact, ...],
    visual_facts: tuple[AttackVisualEffectFact, ...] | None,
    directional: bool,
    collect_sight: bool = True,
) -> AttackStageFactNeeds:
    """Find only still-missing facts for the same admitted target plan."""
    if isinstance(plan, EmptyAttackPlan):
        return AttackStageFactNeeds()
    supplied = {fact.need for fact in sight_facts}
    needs = attack_sight_needs(snapshot, plan, directional=directional) if collect_sight else ()
    return AttackStageFactNeeds(
        sight=tuple(need for need in needs if need not in supplied),
        visual_target_id=(plan.target.entity_id if directional and visual_facts is None else None),
    )


def attack_stage_fact_needs(
    snapshot: CombatSnapshot,
    actor_id: str,
    intent: CombatIntentPayload,
    loader: AssetLoader,
    *,
    sight_facts: tuple[CreatureSightFact, ...] = (),
    visual_facts: tuple[AttackVisualEffectFact, ...] | None = None,
    directional: bool = True,
    position_only: bool = False,
    collect_sight: bool = True,
) -> AttackStageFactNeeds:
    """Prepare once and declare only still-missing facts for its admitted stage.

    The caller verifies its request binding and authority before calling. A
    known illegal or unsupported target has no downstream facts to fetch. A
    confirmed empty visual list needs no World read, while ``None`` asks for
    that selected creature's rows. Position-only Query never probes occupant
    identity.
    """
    if snapshot_equipment_kind_failure(snapshot, loader) or ordinary_attack_opportunity_failure(
        snapshot, loader
    ):
        return AttackStageFactNeeds()
    with scoped_lib_loader(loader):
        admission = prepare_attack(
            snapshot, actor_id, intent, loader, common_weapons=True, position_only=position_only
        )
    if admission.error is not None and admission.error.code == "attack.position":
        state = snapshot.combat_state
        return AttackStageFactNeeds(
            position_ids=tuple(
                entity_id
                for entity_id in (actor_id, intent.target_id)
                if entity_id is not None and entity_id not in state.actor_zone
            )
        )
    if admission.status != "accepted" or admission.plan is None:
        return AttackStageFactNeeds()
    return _plan_fact_needs(
        snapshot,
        admission.plan,
        sight_facts=sight_facts,
        visual_facts=visual_facts,
        directional=directional,
        collect_sight=collect_sight,
    )


def attack_request_fact_needs(
    request: RuleEvaluationRequest, loader: AssetLoader
) -> AttackStageFactNeeds:
    """Declare a formal attack's next sight and visual reads in one preparation."""
    verify_ruleset(request.ruleset_binding, loader)
    if (
        request.operation_kind != "combat.intent"
        or not isinstance(request.state_snapshot, CombatSnapshot)
        or not isinstance(request.payload, CombatIntentPayload)
        or request.payload.intent_type != "attack"
    ):
        return AttackStageFactNeeds()
    return attack_stage_fact_needs(
        request.state_snapshot,
        request.actor_id,
        request.payload,
        loader,
        sight_facts=request.creature_sight_facts,
        visual_facts=request.faerie_fire_visual_facts,
        directional=request.schema_version == "engine-evaluation/49",
    )


def attack_fact_needs(
    request: RuleEvaluationRequest, loader: AssetLoader
) -> tuple[CreatureSightNeed, ...]:
    """Ask for sight only after the same ordinary attack preflight admits the request."""
    return attack_request_fact_needs(request, loader).sight


def attack_visual_fact_target(request: RuleEvaluationRequest, loader: AssetLoader) -> str | None:
    """Name the admitted creature for World visual facts; empty aim needs none."""
    verify_ruleset(request.ruleset_binding, loader)
    if (
        request.schema_version != "engine-evaluation/49"
        or request.operation_kind != "combat.intent"
        or not isinstance(request.state_snapshot, CombatSnapshot)
        or not isinstance(request.payload, CombatIntentPayload)
        or request.payload.intent_type != "attack"
    ):
        return None
    return attack_stage_fact_needs(
        request.state_snapshot,
        request.actor_id,
        request.payload,
        loader,
        sight_facts=request.creature_sight_facts,
        visual_facts=None,
        collect_sight=False,
    ).visual_target_id


def _attack_context(
    snapshot: CombatSnapshot,
    intent: CombatIntentPayload,
    plan: AttackPlan,
    actor: Combatant,
    actors: Collection[Combatant],
    rng: random.Random,
    emit: Callable[[CombatEvent], None],
    speed: Callable[[Combatant], int],
    sight_facts: tuple[CreatureSightFact, ...],
    *,
    directional: bool = False,
    loader: AssetLoader | None = None,
    visual_facts: tuple[AttackVisualEffectFact, ...] | None = None,
    ac_bonus: int = 0,
    hit_reaction: Callable[[AttackHitContext], int] | None = None,
    next_damage_id: Callable[..., str] | None = None,
    damage_completed: Callable[[DamageInstanceContext], None] | None = None,
) -> ActivityResolutionContext:
    """Build ordinary attack roll inputs for execution and preview.

    Visual effect claims require the explicit loader used for the attack.
    """
    state = snapshot.combat_state
    sight = attack_sight_values(snapshot, plan, sight_facts, directional=directional)
    if sight is None:
        raise ValueError("ordinary attack requires exact creature sight facts")
    fear_visible = sight.fear_source_visible
    ranged_in_melee = sight.adjacent_enemy_sees_attacker
    pack_tactics, in_sunlight = attack_monster_trait_facts(snapshot, actor, plan.target)
    if visual_facts:
        if loader is None:
            raise ValueError("visual attack facts require a verified loader")
        if failure := faerie_fire_binding_failure(visual_facts, loader):
            raise ValueError(failure)
    visual = faerie_fire_attack_sources(
        visual_facts if directional else (),
        target_id=plan.target.entity_id,
        attacker_sees_target=sight.attacker_sees_target,
    )
    if visual is None:
        raise ValueError("attack visual facts are incomplete")
    bands = plan.range_bands_ft
    dodge_speed_actor = plan.target
    if plan.target_walk_bonus:
        dodge_speed_actor = plan.target.model_copy(
            update={"base_speed": plan.target.base_speed + plan.target_walk_bonus}
        )
    return build_activity_context(
        actor,
        [plan.target],
        rng=rng,
        event_emitter=emit,
        slot_level=None,
        base_spell_level=None,
        spellcasting_ability=None,
        concentration=False,
        source_passive_effects=[],
        spell_book={},
        passive_damage_modifiers=_attack_passive_modifiers(snapshot, actors, loader),
        target_distance_ft={plan.target.entity_id: plan.distance_ft}
        if plan.distance_ft is not None
        else {},
        target_dodging={
            plan.target.entity_id: sight.target_sees_attacker
            and attack_rules.dodge_benefit_active(
                plan.target, effective_speed=speed(dodge_speed_actor)
            )
        },
        target_cover={plan.target.entity_id: plan.cover},
        target_unseen={plan.target.entity_id: not sight.attacker_sees_target},
        target_visual_attack_advantage={plan.target.entity_id: bool(visual.sources.advantage)},
        target_visual_effect_instances={
            plan.target.entity_id: tuple(
                (effect.source_id, effect.effect_id) for effect in visual.qualifying_effects
            )
        },
        attacker_unseen_by={plan.target.entity_id: not sight.target_sees_attacker},
        target_invisibility_pierced={plan.target.entity_id: visual.suppresses_invisible},
        target_beyond_normal_range={
            plan.target.entity_id: bool(
                bands and plan.distance_ft is not None and plan.distance_ft > bands[0]
            )
        },
        target_ac_floor={plan.target.entity_id: plan.target_ac_floor}
        if plan.target_ac_floor is not None
        else None,
        attacker_ranged_in_melee=ranged_in_melee,
        attacker_fear_source_in_sight=fear_visible,
        attacker_sapped=actor.entity_id in state.sap_marks,
        pack_tactics_ally_adjacent=pack_tactics,
        attacker_in_sunlight=in_sunlight,
        d20_test_penalty={actor.entity_id: d20_test_penalty(actor.conditions)},
        use_versatile_damage=intent.two_handed
        and attack_rules.versatile_grip_applies(plan.weapon, plan.distance_ft),
        is_proficient_attack=attack_rules.is_proficient_with_weapon(actor, plan.weapon),
        stat_block_magnitudes=attack_rules.stat_block_magnitudes(actor)
        if intent.stat_block_action_id
        else None,
        attack_origin="monster" if intent.stat_block_action_id else "action",
        turn_serial=state.turn_serial,
        damage_instance_id_provider=next_damage_id,
        damage_instance_resolved=damage_completed,
        attack_hit_reaction=hit_reaction,
        save_modifiers={plan.target.entity_id: {"passive_ac_bonus": str(ac_bonus)}}
        if ac_bonus
        else {},
    )


class PreviewDiceDrawError(RuntimeError):
    """A variable attack input prevents an exact read-only preview."""


class _NoDiceRandom(random.Random):
    """Reject every attempted dice draw in a read-only preview."""

    def __init__(self) -> None:
        """Avoid even seeding an unused random stream."""

    def random(self) -> float:
        """Reject floating draws as well as d20 draws."""
        raise PreviewDiceDrawError("preview cannot draw dice")

    def getrandbits(self, k: int) -> int:
        """Reject integer draws used by range helpers."""
        raise PreviewDiceDrawError("preview cannot draw dice")


PreviewReason = AdvantageSource


def _attack_passive_modifiers(
    snapshot: CombatSnapshot, actors: Collection[Combatant], loader: AssetLoader | None
) -> dict[str, dict[str, Any]]:
    """Project validated Bless/Bane sources into the existing attack bonus sidecar."""
    modifiers: dict[str, dict[str, Any]] = attack_rules.damage_modifiers(actors)
    effects = [
        effect
        for effect in snapshot.effect_states
        if not effect.disabled and effect.id in {"effect:blessed", "effect:bane"}
    ]
    if not effects:
        return modifiers
    if loader is None:
        raise ValueError("bound attack bonus effects require a verified loader")
    for actor_id, dice in project_save_bonus_dice(effects, loader).items():
        terms = tuple((die.source, f"{'' if die.sign > 0 else '-'}1d{die.sides}") for die in dice)
        if not terms:
            continue
        entry = modifiers.setdefault(actor_id, {})
        entry["passive_to_hit_bonus"] = " + ".join(term for _, term in terms)
        entry["passive_to_hit_bonus_sources"] = terms
    return modifiers


def _attack_extra_dice(
    ctx: ActivityResolutionContext, actor_id: str, weapon: Weapon | None
) -> tuple[int, tuple[ExtraDieGroup, ...]]:
    """Normalize current signed attack bonuses from verified aggregate/source pairs."""
    expressions = [
        (
            ctx.passive_attack_bonus.get(actor_id),
            ctx.passive_attack_bonus_sources.get(actor_id, ()),
            "passive_attack_bonus",
        )
    ]
    if weapon is not None:
        expressions.append(
            (
                ctx.passive_weapon_attack_bonus.get(actor_id),
                ctx.passive_weapon_attack_bonus_sources.get(actor_id, ()),
                "passive_weapon_attack_bonus",
            )
        )
    fixed = 0
    extra_dice: tuple[ExtraDieGroup, ...] = ()
    for expression, sourced, fallback in expressions:
        for source, term in sourced_attack_bonus_terms(expression, sourced, fallback):
            contribution, dice = parse_signed_extra_dice(term, source)
            fixed += contribution
            extra_dice += dice
    return fixed, extra_dice


def preview_attack_hit(
    snapshot: CombatSnapshot,
    intent: CombatIntentPayload,
    plan: AttackPlan,
    sight_facts: tuple[CreatureSightFact, ...] = (),
    *,
    directional: bool = False,
    loader: AssetLoader | None = None,
    visual_facts: tuple[AttackVisualEffectFact, ...] | None = None,
) -> tuple[Fraction, AdvantageMode, tuple[PreviewReason, ...], tuple[PreviewReason, ...]] | None:
    """Count successful kept d20 outcomes using the executable attack's pure helpers.

    This deliberately admits only deterministic ordinary attacks. The RNG
    rejects draws during context or bonus preparation. Grant and reaction
    hooks are not called, so unsupported profiles return unknown.
    """
    if plan.effect_profile != "ordinary" or plan.action_grant is not None:
        return None
    actor, target = plan.actor, plan.target
    local_rng = _NoDiceRandom()

    def ordinary_speed(creature: Combatant) -> int:
        """Match the ordinary computation's condition and exhaustion speed."""
        return project_speeds(
            creature.base_speed,
            creature.movement_modes,
            condition_names=active_condition_names(creature.conditions),
            exhaustion_level=exhaustion_level_of(creature.conditions),
        ).walk

    ctx = _attack_context(
        snapshot,
        intent,
        plan,
        actor,
        plan.participants,
        local_rng,
        lambda event: None,
        ordinary_speed,
        sight_facts,
        directional=directional,
        loader=loader,
        visual_facts=visual_facts,
    )
    governing_ability = _governing_ability(plan.activity, ctx, plan.weapon)
    sources = attack_advantage_sources(
        plan.activity,
        ctx,
        target,
        plan.weapon,
        distance_ft=plan.distance_ft,
        target_conditions=ctx.target_conditions.get(target.entity_id, []),
        governing_ability=governing_ability,
        heavy_disadvantage=_weapon_heavy_disadvantage(plan.weapon, actor),
    )
    bonus = _attack_roll_flat_bonus(plan.activity, ctx, plan.weapon, governing_ability)
    try:
        fixed, extra_dice = _attack_extra_dice(ctx, actor.entity_id, plan.weapon)
        bonus += fixed
    except ValueError:
        return None
    ac = _target_effective_ac(ctx, target)
    threshold = plan.activity.attack.critical.threshold or 20
    if attack_dice_fact_check(sources, extra_dice) or attack_hit_fact_check(bonus, ac, threshold):
        return None
    mode = resolve_mode(sources)
    advantage_reasons = sources.advantage
    disadvantage_reasons = sources.disadvantage
    chance = exact_attack_odds(
        bonus,
        ac,
        sources,
        extra_dice=extra_dice,
        critical_threshold=threshold,
        auto_crit_on_hit=conditions_auto_crit_within_5ft(
            ctx.target_conditions.get(target.entity_id, []), distance_ft=plan.distance_ft
        ),
    )
    return chance, mode, advantage_reasons, disadvantage_reasons


@dataclass(frozen=True)
class HasteAttackResult(CombatComputationResult):
    """Retain the captured follow-up proposals alongside mechanical attack evidence."""

    follow_ups: tuple[EffectFollowUpCreate, ...]


def _pay_attack(plan: AttackPlan | EmptyAttackPlan) -> Combatant:
    """Debit one attack from the admitted grant or the ordinary attack budget."""
    actor = plan.actor
    if plan.action_grant is not None:
        return actor.model_copy(update=grant_payment_for_effect(actor, plan.action_grant))
    return spend_attack_budget(
        actor,
        new_action=attack_rules.attack_action_is_spent(actor),
        attacks=1,
        payment=ordinary_action_payment(actor),
    )


def execute_empty_attack(
    snapshot: CombatSnapshot,
    intent: CombatIntentPayload,
    plan: EmptyAttackPlan,
    rng: random.Random,
    *,
    sight_facts: tuple[CreatureSightFact, ...] = (),
    loader: AssetLoader | None = None,
    no_roll: bool = False,
) -> CombatComputationResult:
    """Pay for an empty-cell miss, retaining legacy rolled attack events."""
    if no_roll:
        outcome = resolve_attack_hit(None, None, None, empty_position=True)
        if outcome.is_hit or outcome.is_crit:
            raise ValueError("empty position must miss without a die")
        computation = _AttackComputation(snapshot, rng)
        computation.stage_reason = "complex_mechanics"
        actor = plan.actor
        computation.emit(
            IntentSubmitted(actor_id=actor.entity_id, intent_type="attack", target_id=None)
        )
        paid = _pay_attack(plan)
        computation.actors[actor.entity_id] = record_budget_changes(actor, paid)
        computation.emit(
            AttackMissedPosition(attacker_id=actor.entity_id, target_cell=plan.target_cell)
        )
        return computation.result()
    sight = empty_position_advantage_sight_values(snapshot, plan, sight_facts)
    if sight is None:
        raise ValueError("empty position requires exact attacker-only sight facts")
    computation = _AttackComputation(snapshot, rng)
    computation.stage_reason = "complex_mechanics"
    before = plan.actor
    computation.emit(
        IntentSubmitted(actor_id=before.entity_id, intent_type="attack", target_id=None)
    )
    actor = _pay_attack(plan)
    computation.actors[actor.entity_id] = actor
    bands = plan.range_bands_ft
    pack_tactics, in_sunlight = attack_monster_trait_facts(snapshot, actor, None)
    ctx = build_activity_context(
        actor,
        [],
        rng=rng,
        event_emitter=computation.emit,
        slot_level=None,
        base_spell_level=None,
        spellcasting_ability=None,
        concentration=False,
        source_passive_effects=[],
        spell_book={},
        passive_damage_modifiers=_attack_passive_modifiers(
            snapshot, computation.actors.values(), loader
        ),
        save_modifiers={},
        target_distance_ft={"": plan.distance_ft},
        target_unseen={"": True},
        target_beyond_normal_range={"": bool(bands and plan.distance_ft > bands[0])},
        attacker_ranged_in_melee=sight.adjacent_enemy_sees_attacker,
        attacker_fear_source_in_sight=sight.fear_source_visible,
        attacker_sapped=actor.entity_id in snapshot.combat_state.sap_marks,
        pack_tactics_ally_adjacent=pack_tactics,
        attacker_in_sunlight=in_sunlight,
        d20_test_penalty={actor.entity_id: d20_test_penalty(actor.conditions)},
        is_proficient_attack=attack_rules.is_proficient_with_weapon(actor, plan.weapon),
        stat_block_magnitudes=attack_rules.stat_block_magnitudes(actor)
        if intent.stat_block_action_id
        else None,
        attack_origin="monster" if intent.stat_block_action_id else "action",
        turn_serial=snapshot.combat_state.turn_serial,
    )
    ability = _governing_ability(plan.activity, ctx, plan.weapon)
    sources = empty_position_advantage_sources(
        plan.activity,
        ctx,
        plan.weapon,
        distance_ft=plan.distance_ft,
        governing_ability=ability,
        heavy_disadvantage=_weapon_heavy_disadvantage(plan.weapon, actor),
    )
    bonus = _attack_roll_flat_bonus(plan.activity, ctx, plan.weapon, ability)
    fixed, extra_dice = _attack_extra_dice(ctx, actor.entity_id, plan.weapon)
    bonus += fixed
    if attack_dice_fact_check(sources, extra_dice):
        raise ValueError("empty-position attack dice facts are incomplete")
    rolled = roll_attack_dice(rng, bonus, sources, extra_dice=extra_dice)
    detail = RollDetail(
        status="rolled",
        d20=RollD20Detail(
            faces=list(rolled.d20.faces),
            kept_index=rolled.d20.kept_index,
            origin="forced" if rolled.d20.forced else "rng",
        ),
        modifiers=[
            RollFixedModifier(source="attack_bonus", value=bonus),
            *(
                RollDieModifier(
                    source=part.group.source,
                    sides=part.group.sides,
                    face=face,
                    value=part.group.sign * face,
                )
                for part in rolled.extra_rolls
                for face in part.faces
            ),
        ],
    )
    computation.emit(
        AttackMissedPosition(
            attacker_id=actor.entity_id,
            target_cell=plan.target_cell,
            roll_total=rolled.total,
            advantage=rolled.d20.mode,
            natural=rolled.d20.kept,
            modifier=bonus,
            advantage_sources=list(sources.advantage),
            disadvantage_sources=list(sources.disadvantage),
            roll_detail=detail,
        )
    )
    changed = computation.actors[actor.entity_id]
    computation.actors[actor.entity_id] = record_budget_changes(
        before,
        changed.model_copy(
            update={"attack_rolls_made_this_turn": changed.attack_rolls_made_this_turn + 1}
        ),
    )
    computation.state = computation.state.model_copy(
        update={
            "sap_marks": consume_sap(
                computation.state.sap_marks, actor.entity_id, computation.events
            )
        }
    )
    return computation.result()


def execute_attack(
    snapshot: CombatSnapshot,
    intent: CombatIntentPayload,
    plan: AttackPlan,
    rng: random.Random,
    *,
    loader: AssetLoader | None = None,
    before_hit: Callable[[AttackHitContext], None] | None = None,
    sight_facts: tuple[CreatureSightFact, ...] = (),
    directional: bool = False,
    visual_facts: tuple[AttackVisualEffectFact, ...] | None = None,
) -> CombatComputationResult:
    """Compute attack costs and consequences while retaining the current turn.

    The private result leaves turn boundaries to explicit Pass, so movement and
    any remaining legal actions can still use the same turn.
    """
    from dnd5e_engine.evaluation_haste import HasteComputation
    from dnd5e_engine.evaluation_shield import ShieldComputation

    if plan.effect_profile == "shield":
        if loader is None:
            raise RuntimeError("Shield computation requires the explicit verified loader")
        computation: _AttackComputation = ShieldComputation(snapshot, rng, loader)
    elif plan.effect_profile == "haste":
        computation = HasteComputation(snapshot, rng)
    elif plan.effect_profile in {"concentration", "held_target"}:
        from dnd5e_engine.evaluation_concentration import ConcentrationComputation

        computation = ConcentrationComputation(snapshot, rng)
    else:
        computation = _AttackComputation(snapshot, rng)
    computation.enable_stages()
    before = plan.actor
    computation.emit(
        IntentSubmitted(
            actor_id=before.entity_id, intent_type="attack", target_id=plan.target.entity_id
        )
    )
    actor = _pay_attack(plan)
    computation.actors[actor.entity_id] = actor
    computation.sample_stage("attack_execution", (actor.entity_id,))

    def react_to_hit(attack: AttackHitContext) -> int:
        """Reach the private checkpoint before applying the existing reactions."""
        if before_hit is not None:
            before_hit(attack)
        if isinstance(computation, ShieldComputation):
            return computation.hit_reaction(attack)
        return attack.effective_ac

    # The fixed target's ongoing bonus was folded into plan.target.ac during
    # admission. Shield's new reaction uses hit_reaction's before/after delta.
    ac_bonus = 0
    ctx = _attack_context(
        snapshot,
        intent,
        plan,
        actor,
        computation.actors.values(),
        rng,
        computation.emit,
        computation.speed,
        sight_facts,
        directional=directional,
        loader=loader,
        visual_facts=visual_facts,
        ac_bonus=ac_bonus,
        hit_reaction=react_to_hit
        if before_hit is not None or isinstance(computation, ShieldComputation)
        else None,
        next_damage_id=computation.next_damage_id,
        damage_completed=computation.damage_completed,
    )
    resolve_activity(plan.activity, ctx, weapon=plan.weapon)
    marks = consume_sap(computation.state.sap_marks, actor.entity_id, computation.events)
    for mastery, target in ctx.mastery_procs:
        if mastery != "sap":
            raise RuntimeError("unadmitted mastery proc")
        marks = apply_sap(marks, actor.entity_id, target)
    computation.state = computation.state.model_copy(update={"sap_marks": marks})
    computation.actors[actor.entity_id] = record_budget_changes(
        before, computation.actors[actor.entity_id]
    )
    if computation.damage:
        raise RuntimeError("attack left an incomplete damage instance")
    result = computation.result()
    if isinstance(computation, HasteComputation):
        return HasteAttackResult(
            result.candidate_state,
            result.proposed_events,
            result.stage_facts,
            tuple(computation.follow_ups),
        )
    return result
