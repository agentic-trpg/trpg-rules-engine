"""``attack`` kind handler for the Activity resolver.

A Foundry ``AttackActivity`` (``attack-data.mjs``) rolls a d20 attack vs the
target's AC; on a hit it rolls the weapon's base damage (when
``damage.include_base``) plus the activity's own ``damage.parts``, doubling the
dice and adding ``damage.critical.bonus`` on a crit. Canonical SRD 5.2 examples:
Fire Bolt (a ranged spell attack, single ``1d10`` fire activity part, no base
weapon), the Longsword (base ``1d8`` slashing, no activity parts), and the Mace
of Smiting (+1 weapon, base ``1d6`` bludgeoning, ``damage.critical.bonus == "7"``).

MIRRORS, does not import from, ``effects/attack.py`` + ``effects/damage.py``:

* The natural-d20 roll goes through the shared SRD 5.2 attack dice primitive
  ``activities/d20.py::roll_attack_dice``, honoring ``ctx.variables["force_d20"]``
  (the test seam, first target only) as ``forced_natural``. Advantage /
  disadvantage is LIVE (F2b): the mode is resolved from two typed source
  families — the attacker's own ``flags.advantage.attack`` /
  ``flags.disadvantage.attack`` effect changes (``attacker_advantage_flags`` →
  source ``"flag"``) and the condition-derived half
  (``rules/conditions.py::condition_attack_source_modes``, expanding implied
  names once per side and qualifying each condition's own clauses; both sides
  can produce either direction). Any advantage plus any
  disadvantage cancel to ``normal`` (SRD §Advantage and Disadvantage). A mode is
  only ever active when a source exists, so a scenario with no advantage
  producer still consumes exactly ONE d20 draw per target and its seeded stream
  is unchanged. The same flags additionally GATE the SRD §Sneak Attack trigger
  below. Prone (distance-aware via ``ctx.target_distance_ft``) and Grappled (via
  ``ctx.attacker_grappler_id``) are live since C12; unseen / long-range sources
  are C15/C16b.
* Hit / crit / miss uses ``activities/d20.py::resolve_attack_hit``: natural
  20 → auto crit+hit, natural 1 → auto miss, else ``total >= AC`` (SRD §Rolling
  1 or 20 / §Making an Attack). The crit threshold is ``attack.critical.threshold
  or 20``.
* Crit dice doubling + the modifier-once rule run through
  ``dice.roll_damage_part(crit=...)`` (SRD §Critical Hits). The activity-level
  ``damage.critical.bonus`` is a flat formula added ONCE on a crit, assigned to
  the first resolved damage type, mirroring ``effects/damage.py`` /
  ``activities/damage.py``.

Attack-bonus model (Foundry-structural / SRD-2024 ground truth):

* ``attack.flat`` True → the parsed ``attack.bonus`` formula ALONE — no ability
  mod, no proficiency, no weapon bonus (Foundry's flat-attack escape hatch).
* Otherwise → governing ability mod + proficiency (when ``ctx.is_proficient_attack``)
  + parsed ``attack.bonus`` formula + the weapon's ``magical_bonus`` (a +N weapon
  adds N to the attack roll). The governing ability is ``attack.ability`` when set;
  else the weapon's SRD default (melee non-finesse → STR, ranged → DEX, finesse →
  the better of STR/DEX) when a weapon is supplied; else the caster's spellcasting
  ability for a spell attack (Foundry stores ``""`` and resolves the default at
  runtime — see ``_governing_ability`` / ``_weapon_default_ability``).

Base weapon damage (``damage.include_base`` with a weapon supplied): each
``Weapon.damage_parts`` entry is rolled (crit-doubled on a crit) keyed by its
``damage_type``; the governing ability mod AND the weapon's ``magical_bonus`` are
added to the FIRST weapon damage part (Foundry folds ``@mod`` into the first
weapon damage term, and a +N weapon adds N to damage as well as to-hit — SRD
§Magic Weapons). The weapon ``DamagePart.dice`` is a bare ``"1d8"`` with no mod
baked in, so the mod is added here, not double-counted.
"""

from __future__ import annotations

import logging
import random
import re
from collections import defaultdict
from dataclasses import replace
from typing import TYPE_CHECKING, Final

from dnd5e_srd_data.schema.item import WeaponProperty
from dnd5e_srd_data.schema.monster import MonsterTraitMechanic

from dnd5e_engine.activities.apply import apply_damage, damage_type_can_apply
from dnd5e_engine.activities.context import (
    AttackHitContext,
    AttackPreRollContext,
    AttackResolutionContext,
    AttackRiderPreparation,
    AttackRollModifier,
    DamageInstanceContext,
)
from dnd5e_engine.activities.d20 import (
    AdvantageSources,
    AttackDiceResult,
    ExtraDieGroup,
    ExtraDieRoll,
    attack_dice_fact_check,
    attack_hit_fact_check,
    attack_hit_static_fact_check,
    parse_signed_extra_dice,
    resolve_attack_hit,
    roll_attack_dice,
    roll_d20_test,
)
from dnd5e_engine.activities.dice import roll_damage_part, roll_expr, validate_expression
from dnd5e_engine.activities.effects import apply_activity_effects
from dnd5e_engine.activities.forced_movement import request_forced_movement
from dnd5e_engine.activities.formula import resolve_damage_block, resolve_roll_data
from dnd5e_engine.activities.mastery import apply_mastery_on_hit, apply_mastery_on_miss
from dnd5e_engine.events import (
    AdvantageMode,
    AdvantageSource,
    AttackRolled,
    CombatEvent,
    DamageApplied,
    RollD20Detail,
    RollDetail,
    RollDieModifier,
    RollFixedModifier,
)
from dnd5e_engine.rules.armor_class import apply_armor_class_floor
from dnd5e_engine.rules.conditions import (
    active_condition_names,
    condition_attack_source_modes,
    conditions_auto_crit_within_5ft,
)
from dnd5e_engine.spatial import cover_bonus

if TYPE_CHECKING:
    from dnd5e_srd_data.schema.common import AttackActivity, DamagePart, DamagePartBlock
    from dnd5e_srd_data.schema.item import Weapon

    from dnd5e_engine.types.combat import Combatant

    from .context import ActivityResolutionContext, AttackOrigin

_LOGGER = logging.getLogger(__name__)

# In-crit signal key consumed by the shared dice helper's crit path — the same
# convention ``activities/damage.py`` reads. Scoped to a single target+call here.
_IN_CRIT = "in_crit"

# SRD 5.2 Archery: "You gain a +2 bonus to attack rolls you make with Ranged weapons."
_ARCHERY_BONUS: Final = 2


def _normalized_attack_bonus(
    terms: tuple[tuple[str, str], ...],
) -> tuple[int, tuple[ExtraDieGroup, ...]]:
    """Split each attack sidecar into fixed and dice terms with its own source."""
    fixed = 0
    groups: list[ExtraDieGroup] = []
    for source, expression in terms:
        value, dice = parse_signed_extra_dice(expression, source)
        fixed += value
        groups.extend(dice)
    return fixed, tuple(groups)


def _checked_attack_bonus_terms(
    terms: tuple[tuple[str, str], ...],
) -> tuple[int, tuple[ExtraDieGroup, ...]] | None:
    """Prepare additive bonus dice or validate a legal general formula, without RNG."""
    if any(not isinstance(source, str) or not source for source, _ in terms):
        raise ValueError("attack extra die source is missing")
    try:
        return _normalized_attack_bonus(terms)
    except ValueError:
        # Direct contexts may use min/max or multiplication. Their established
        # evaluator retains the draw order, but malformed input fails now.
        validate_expression(" + ".join(value for _, value in terms))
        return None


def sourced_attack_bonus_terms(
    expression: str | None,
    sourced: tuple[tuple[str, str], ...],
    fallback_source: str,
) -> tuple[tuple[str, str], ...]:
    """Prefer verified per-effect terms; reject disagreement with their aggregate."""
    if not expression:
        if sourced:
            raise ValueError("sourced attack bonus has no aggregate expression")
        return ()
    if not sourced:
        return ((fallback_source, expression),)
    joined = " ".join(value for _, value in sourced).lstrip("+").strip()
    if joined != expression.strip():
        raise ValueError("sourced attack bonus disagrees with aggregate expression")
    return sourced


def _roll_attack_bonus(
    rng: random.Random,
    modifier: int,
    sources: AdvantageSources,
    terms: tuple[tuple[str, str], ...],
    *,
    forced_natural: int | None = None,
    prepared: tuple[int, tuple[ExtraDieGroup, ...]] | None = None,
    prechecked: bool = False,
) -> AttackDiceResult:
    """Use sourced additive dice, preserving general legacy formula semantics.

    A general expression remains executable by the established arithmetic
    evaluator. Its faces cannot be represented as signed additive terms, so
    that compatibility path retains the total without claiming face provenance.
    """
    if prepared is None and not prechecked:
        prepared = _checked_attack_bonus_terms(terms)
    if prepared is None:
        # Existing direct contexts and projected effects may use min/max or
        # multiplication. Preserve the old combined expression and draw order.
        expression = " + ".join(value for _, value in terms)
        roll = roll_d20_test(rng, modifier, sources, forced_natural=forced_natural)
        return AttackDiceResult(roll, (), roll.total + roll_expr(expression, rng))
    fixed, groups = prepared
    return roll_attack_dice(
        rng, modifier + fixed, sources, extra_dice=groups, forced_natural=forced_natural
    )


def _attack_bonus_details(
    terms: tuple[tuple[str, str], ...], rolls: tuple[ExtraDieRoll, ...]
) -> list[RollFixedModifier | RollDieModifier]:
    """Project every fixed term and signed face into existing event evidence."""
    try:
        fixed = [
            RollFixedModifier(source=source, value=value)
            for source, expression in terms
            if (value := parse_signed_extra_dice(expression, source)[0])
        ]
    except ValueError:
        return []
    dice = [
        RollDieModifier(
            source=roll.group.source,
            sides=roll.group.sides,
            face=face,
            value=roll.group.sign * face,
        )
        for roll in rolls
        for face in roll.faces
    ]
    return [*fixed, *dice]


def _fighting_style_attack_bonus(ctx: ActivityResolutionContext, weapon: Weapon | None) -> int:
    """Archery's +2 on a Ranged weapon's attack roll. It stacks on a host-pinned
    to-hit bonus, like the engine's other situational bonuses (Bless, a magic
    weapon's sidecar): the pin is the character's base bonus, not a total."""
    if "archery" in ctx.caster.fighting_styles and _is_ranged_weapon(weapon):
        return _ARCHERY_BONUS
    return 0


def resolve_attack(
    activity: AttackActivity,
    ctx: ActivityResolutionContext,
    *,
    weapon: Weapon | None = None,
) -> None:
    """Roll an attack vs each target and apply on-hit damage.

    For each target: compute the attack bonus once (it does not vary per target),
    roll the natural d20, derive hit/crit, emit ``AttackRolled``, and on a hit roll
    + apply the base weapon damage and the activity damage parts (crit-doubled, with
    the activity crit bonus on a crit), then fire the activity's effect riders
    (``EffectApplied`` then ``ConditionApplied``). Foundry applies attack riders on
    a HIT only — a miss applies no rider.
    """
    governing_ability = _governing_ability(activity, ctx, weapon)
    # SRD 5.2 Exhaustion — an attack roll is a D20 Test, so the flat
    # ``-2 x level`` penalty rides on the attack bonus (no extra draw).
    # A carrier's bonus can contain dice. Resolve it only after the first
    # pre-roll hook accepts the attack, preserving draw-free rejection.
    attack_bonus: int | None = None
    cast_level = ctx.slot_level or ctx.base_spell_level or 0
    # SRD §Bless / §Bane apply a signed d4 to the affected creature's OWN attack
    # rolls (keyed on the attacker). Rolled once per attack so each swing draws a
    # fresh d4 in the seeded stream — mirrors save_primitive's passive_save_bonus.
    attack_bonus_expr = ctx.passive_attack_bonus.get(ctx.caster.entity_id)
    bonus_terms: list[tuple[str, str]] = []
    bonus_terms.extend(
        sourced_attack_bonus_terms(
            attack_bonus_expr,
            ctx.passive_attack_bonus_sources.get(ctx.caster.entity_id, ()),
            "effect:attack_bonus",
        )
    )
    # SRD §Making an Attack / §Magic Items — a magic weapon's bonus applies to
    # BOTH the attack roll and the damage roll made with it (the to-hit
    # analogue of ``passive_weapon_damage_bonus``, gated on a weapon being
    # present so it never leaks into a spell attack). Folded into the SAME
    # signed extra dice sequence after the d20, keeping the seeded stream
    # shape unchanged when neither sidecar is populated (the default case).
    if weapon is not None:
        weapon_attack_bonus_expr = ctx.passive_weapon_attack_bonus.get(ctx.caster.entity_id)
        bonus_terms.extend(
            sourced_attack_bonus_terms(
                weapon_attack_bonus_expr,
                ctx.passive_weapon_attack_bonus_sources.get(ctx.caster.entity_id, ()),
                "weapon:attack_bonus",
            )
        )
    attack_bonus_terms = tuple(bonus_terms)

    # SRD 5.2 Heavy — ability-score-invariant per attack (see docstring);
    # computed once, outside the per-target loop.
    heavy_disadvantage = _weapon_heavy_disadvantage(weapon, ctx.caster)

    # SRD 5.2 §Weapon Mastery — Cleave (C15 Task 7): "You can make this
    # extra attack only once per turn." ``ctx.cleave_available`` already
    # carries the per-turn cap from the orchestrator; this local flag caps
    # the chain to once per RESOLUTION as well (a multi-target attack
    # activity must not chain off every hit).
    cleave_fired = False

    for index, target in enumerate(ctx.targets):
        if ctx.attack_continuation_allowed is not None and not ctx.attack_continuation_allowed():
            break
        distance_ft = ctx.target_distance_ft.get(target.entity_id)
        sources, _target_vex_advantage = _attack_roll_sources(
            activity,
            ctx,
            target,
            weapon,
            distance_ft=distance_ft,
            target_conditions=ctx.target_conditions.get(target.entity_id, []),
            governing_ability=governing_ability,
            heavy_disadvantage=heavy_disadvantage,
        )
        sources, roll_bonus = _prepare_attack_roll(
            activity, ctx, target, weapon, governing_ability, sources
        )
        # The prepared sources, bonus and existing AC projection are the facts
        # this actual roll consumes. Check dice facts before bonus-formula RNG,
        # then hit facts before drawing its d20.
        # General legacy bonus arithmetic remains executable in _roll_attack_bonus;
        # it has no additive face decomposition to assert here.
        prepared = _checked_attack_bonus_terms(attack_bonus_terms)
        fixed, extra_dice = prepared if prepared is not None else (0, ())
        if attack_dice_fact_check(sources, extra_dice):
            raise ValueError("attack dice facts are incomplete")
        effective_ac = _target_effective_ac(ctx, target)
        threshold = activity.attack.critical.threshold or 20
        if attack_hit_static_fact_check(effective_ac, threshold):
            raise ValueError("attack hit facts are incomplete")
        if attack_bonus is None:
            attack_bonus = _attack_roll_flat_bonus(activity, ctx, weapon, governing_ability)
        roll_bonus += attack_bonus
        if attack_hit_fact_check(roll_bonus + fixed, effective_ac, threshold):
            raise ValueError("attack hit facts are incomplete")
        dice = _roll_attack_bonus(
            ctx.rng,
            roll_bonus,
            sources,
            attack_bonus_terms,
            forced_natural=_forced_d20(ctx, index),
            prepared=prepared,
            prechecked=True,
        )
        roll = dice.d20
        mode: AdvantageMode = roll.mode
        natural, total = roll.kept, dice.total
        # SRD 5.2 §Cover — half (+2) / three-quarters (+5) cover raises the
        # target's EFFECTIVE AC for this attack only; total cover is filtered
        # upstream (the target is never reachable as a resolver target at all).
        # SRD Shield — "+5 bonus to AC, including against the triggering
        # attack" a pre-armed reaction can land an AC-bonus active
        # effect on the target between the trigger and this comparison; the
        # natural roll itself is never touched, only this comparison.
        auto_crit = conditions_auto_crit_within_5ft(
            ctx.target_conditions.get(target.entity_id, []), distance_ft=distance_ft
        )
        is_crit, is_hit = _resolve_hit_outcome(
            natural, total, effective_ac, activity, auto_crit_on_hit=auto_crit
        )

        # SRD 5.2 Bardic Inspiration: "Once within the next hour when the
        # creature fails a D20 Test, the creature can roll the Bardic
        # Inspiration die and add the number rolled to the d20, potentially
        # turning the failure into a success." Drawn after the d20 and the
        # Bless-style dice, only on a miss the die could turn — a natural 1
        # "misses regardless of any modifiers or the target's AC" — and once
        # ("A Bardic Inspiration die is expended when it's rolled").
        if ctx.granted_die and not is_hit and natural != 1 and not ctx.granted_die_rolls:
            inspiration = roll_expr(ctx.granted_die, ctx.rng)
            ctx.granted_die_rolls.append(inspiration)
            total += inspiration
            is_crit, is_hit = _resolve_hit_outcome(
                natural, total, effective_ac, activity, auto_crit_on_hit=auto_crit
            )

        is_crit, is_hit = _adjudicate_hit_reaction(
            activity,
            ctx,
            target.entity_id,
            natural=natural,
            total=total,
            effective_ac=effective_ac,
            is_crit=is_crit,
            is_hit=is_hit,
            auto_crit=auto_crit,
        )
        ctx.event_emitter(
            AttackRolled(
                attacker_id=ctx.caster.entity_id,
                target_id=target.entity_id,
                roll_total=total,
                advantage=mode,
                is_crit=is_crit,
                is_hit=is_hit,
                is_opportunity_attack=ctx.is_opportunity_attack,
                natural=roll.kept,
                modifier=roll_bonus,
                sources=list(roll.sources),
                advantage_sources=list(sources.advantage),
                disadvantage_sources=list(sources.disadvantage),
                visual_effect_instances=ctx.target_visual_effect_instances.get(
                    target.entity_id, ()
                ),
                roll_detail=RollDetail(
                    status="rolled",
                    d20=RollD20Detail(
                        faces=list(roll.faces),
                        kept_index=roll.kept_index,
                        origin="forced" if roll.forced else "rng",
                    ),
                    modifiers=_attack_bonus_details(attack_bonus_terms, dice.extra_rolls),
                ),
            )
        )

        if is_hit:
            damage_dealt = _apply_on_hit_damage(
                activity,
                ctx,
                target,
                weapon,
                governing_ability,
                is_crit=is_crit,
                sources=sources,
                advantage_mode=mode,
            )
            apply_mastery_on_hit(weapon, ctx, target, governing_ability, damage_dealt=damage_dealt)
            apply_activity_effects(
                activity, ctx, target, save_succeeded=None, cast_level=cast_level
            )
            # SRD 5.2 §Weapon Mastery — Cleave (C15 Task 7): "If you hit a
            # creature with a melee attack roll using this weapon, you can
            # make a melee attack roll with the weapon against a second
            # creature ...". Gate + candidate are orchestrator-precomputed
            # (``ctx.cleave_available`` / ``ctx.cleave_candidate``); the
            # chain draws dice ONLY when it actually fires.
            if (
                ctx.cleave_available
                and ctx.cleave_candidate is not None
                and weapon is not None
                and not cleave_fired
            ):
                cleave_fired = True
                _resolve_cleave_chain(
                    activity,
                    ctx,
                    weapon,
                    ctx.cleave_candidate,
                    governing_ability,
                    attack_bonus,
                    attack_bonus_terms,
                    heavy_disadvantage=heavy_disadvantage,
                )
        else:
            apply_mastery_on_miss(weapon, ctx, target, governing_ability)


def _resolve_cleave_chain(
    activity: AttackActivity,
    ctx: ActivityResolutionContext,
    weapon: Weapon,
    candidate: Combatant,
    governing_ability: str | None,
    attack_bonus: int,
    attack_bonus_terms: tuple[tuple[str, str], ...],
    *,
    heavy_disadvantage: bool,
) -> None:
    """SRD 5.2 §Weapon Mastery — Cleave: roll the ONE chained melee attack
    against ``candidate`` (the orchestrator's R5 pick) and, on a hit, apply
    "the weapon's damage, but don't add your ability modifier to that damage
    unless that modifier is negative".

    * To-hit is the FULL main-swing bonus (ability + proficiency + parsed
      ``attack.bonus`` + magical bonus, plus the same Bless/Bane + magic-
      weapon dice sidecar), with a FRESH d20 through ``ctx.rng`` — never the
      ``force_d20`` test seam (that is scoped to the first main target).
      Advantage geometry goes through ``_attack_roll_sources`` exactly like
      a main swing with the candidate's FULL per-target geometry: the
      orchestrator builds every per-target sidecar (visibility, cover,
      distance, range tier, Dodge, Help, Vex, conditions) over the primary
      targets PLUS the candidate (fix round 1), while ``ctx.targets`` stays
      the primary list. A Help or Vex grant held against the candidate is
      therefore honored on — and consumed by — the chained roll ("the next
      attack roll against that creature"). The ``active_condition_names``
      fallback only covers a hand-built context that omitted the candidate.
    * Damage reuses ``_apply_on_hit_damage`` under a LOCAL
      ``dataclasses.replace`` of the context with
      ``suppress_positive_ability_damage_mod=True`` (the Light-property
      mechanic, same wording) — the shared ``ctx`` is never flipped. The
      shallow copy shares ``rng`` / ``variables`` / ``mastery_procs`` /
      ``event_emitter``, so the seeded stream and the writeback channel are
      the same objects. Attribution is ``source_id="mastery:cleave"``.
    * NO re-proc: this chain never calls ``apply_mastery_on_hit`` /
      ``apply_mastery_on_miss`` or ``apply_activity_effects`` — a chained
      hit cannot cleave again (or vex/sap/slow/push/topple), by construction.
    * The ``("cleave", candidate_id)`` marker is appended to
      ``ctx.mastery_procs`` whenever the chain ROLLS (hit or miss — "you can
      make this extra attack only once per turn" caps the attack, not the
      hit); the orchestrator folds it into ``cleave_spent_this_turn``.
    """
    if ctx.attack_continuation_allowed is not None and not ctx.attack_continuation_allowed():
        return
    cid = candidate.entity_id
    distance_ft = ctx.target_distance_ft.get(cid)
    candidate_conditions = ctx.target_conditions.get(cid) or active_condition_names(
        candidate.conditions
    )
    sources, _vex = _attack_roll_sources(
        activity,
        ctx,
        candidate,
        weapon,
        distance_ft=distance_ft,
        target_conditions=candidate_conditions,
        governing_ability=governing_ability,
        heavy_disadvantage=heavy_disadvantage,
    )
    sources, extra_bonus = _prepare_attack_roll(
        activity, ctx, candidate, weapon, governing_ability, sources
    )
    roll_bonus = attack_bonus + extra_bonus
    prepared = _checked_attack_bonus_terms(attack_bonus_terms)
    fixed, extra_dice = prepared if prepared is not None else (0, ())
    if attack_dice_fact_check(sources, extra_dice):
        raise ValueError("attack dice facts are incomplete")
    effective_ac = _target_effective_ac(ctx, candidate)
    threshold = activity.attack.critical.threshold or 20
    if attack_hit_static_fact_check(effective_ac, threshold):
        raise ValueError("attack hit facts are incomplete")
    if attack_hit_fact_check(roll_bonus + fixed, effective_ac, threshold):
        raise ValueError("attack hit facts are incomplete")
    dice = _roll_attack_bonus(
        ctx.rng, roll_bonus, sources, attack_bonus_terms, prepared=prepared, prechecked=True
    )
    roll = dice.d20
    total = dice.total
    auto_crit = conditions_auto_crit_within_5ft(candidate_conditions, distance_ft=distance_ft)
    is_crit, is_hit = _resolve_hit_outcome(
        roll.kept, total, effective_ac, activity, auto_crit_on_hit=auto_crit
    )
    is_crit, is_hit = _adjudicate_hit_reaction(
        activity,
        ctx,
        cid,
        natural=roll.kept,
        total=total,
        effective_ac=effective_ac,
        is_crit=is_crit,
        is_hit=is_hit,
        auto_crit=auto_crit,
    )
    ctx.event_emitter(
        AttackRolled(
            attacker_id=ctx.caster.entity_id,
            target_id=cid,
            roll_total=total,
            advantage=roll.mode,
            is_crit=is_crit,
            is_hit=is_hit,
            is_opportunity_attack=ctx.is_opportunity_attack,
            natural=roll.kept,
            modifier=roll_bonus,
            sources=list(roll.sources),
            advantage_sources=list(sources.advantage),
            disadvantage_sources=list(sources.disadvantage),
            visual_effect_instances=ctx.target_visual_effect_instances.get(cid, ()),
            roll_detail=RollDetail(
                status="rolled",
                d20=RollD20Detail(
                    faces=list(roll.faces),
                    kept_index=roll.kept_index,
                    origin="forced" if roll.forced else "rng",
                ),
                modifiers=_attack_bonus_details(attack_bonus_terms, dice.extra_rolls),
            ),
        )
    )
    ctx.mastery_procs.append(("cleave", cid))
    if not is_hit:
        return
    chain_ctx = replace(ctx, suppress_positive_ability_damage_mod=True)
    _apply_on_hit_damage(
        activity,
        chain_ctx,
        candidate,
        weapon,
        governing_ability,
        is_crit=is_crit,
        sources=sources,
        advantage_mode=roll.mode,
        source_id_override="mastery:cleave",
    )


def _prepare_attack_roll(
    activity: AttackActivity,
    ctx: ActivityResolutionContext,
    target: Combatant,
    weapon: Weapon | None,
    governing_ability: str | None,
    sources: AdvantageSources,
) -> tuple[AdvantageSources, int]:
    """Consume one-use grants and validate the full roll before any dice."""
    bonus = 0
    if ctx.attack_roll_modifier is not None:
        modifier = ctx.attack_roll_modifier(ctx.caster.entity_id, target.entity_id)
        sources = _merge_roll_modifier(sources, modifier)
        bonus += modifier.flat_bonus
    if ctx.attack_pre_roll is not None:
        modifier = ctx.attack_pre_roll(
            AttackPreRollContext(
                attacker_id=ctx.caster.entity_id,
                target_id=target.entity_id,
                source_activity_id=activity.id,
                weapon_slug=weapon.slug if weapon is not None else None,
                weapon_category=weapon.weapon_category if weapon is not None else None,
                unarmed=weapon is not None and weapon.slug == "unarmed-strike",
                governing_ability=governing_ability,
                advantage_sources=sources.advantage,
                disadvantage_sources=sources.disadvantage,
                attack_origin=_attack_origin(ctx),
                turn_serial=ctx.turn_serial,
            )
        )
        sources = _merge_roll_modifier(sources, modifier)
        bonus += modifier.flat_bonus
    return sources, bonus


def _merge_roll_modifier(
    sources: AdvantageSources, modifier: AttackRollModifier
) -> AdvantageSources:
    """Combine attack roll modifiers while retaining advantage/disadvantage semantics."""
    return AdvantageSources(
        advantage=()
        if modifier.forgo_all_advantage
        else tuple(_dedupe_preserve_order([*sources.advantage, *modifier.advantage_sources])),
        disadvantage=tuple(
            _dedupe_preserve_order([*sources.disadvantage, *modifier.disadvantage_sources])
        ),
    )


def _attack_origin(ctx: ActivityResolutionContext) -> AttackOrigin:
    """Resolve the position from which the attack is delivered."""
    return (
        "opportunity"
        if ctx.is_opportunity_attack and ctx.attack_origin == "default"
        else ctx.attack_origin
    )


def _target_effective_ac(ctx: ActivityResolutionContext, target: Combatant) -> int:
    """Resolve the target's final Armor Class after ordinary attack-specific modifiers."""
    target_id = target.entity_id
    ordinary_ac = (
        target.ac
        + cover_bonus(ctx.target_cover.get(target_id, "none"))
        + ctx.passive_ac_bonus.get(target_id, 0)
    )
    return apply_armor_class_floor(ordinary_ac, ctx.target_ac_floor.get(target_id))


def _adjudicate_hit_reaction(
    activity: AttackActivity,
    ctx: ActivityResolutionContext,
    target_id: str,
    *,
    natural: int,
    total: int,
    effective_ac: int,
    is_crit: bool,
    is_hit: bool,
    auto_crit: bool,
) -> tuple[bool, bool]:
    """Resolve a provisional hit's reactions without another attack roll."""
    if not is_hit or ctx.attack_hit_reaction is None:
        return is_crit, is_hit
    refreshed_ac = ctx.attack_hit_reaction(
        AttackHitContext(
            attacker_id=ctx.caster.entity_id,
            target_id=target_id,
            source_activity_id=activity.id,
            natural=natural,
            roll_total=total,
            effective_ac=effective_ac,
            is_crit=is_crit,
            is_opportunity_attack=ctx.is_opportunity_attack,
        )
    )
    return _resolve_hit_outcome(natural, total, refreshed_ac, activity, auto_crit_on_hit=auto_crit)


_ATTACKER_DISADVANTAGE_REASONS: dict[str, AdvantageSource] = {
    "poisoned": "attacker:Poisoned",
    "frightened": "attacker:Frightened",
    "prone": "attacker:Prone",
    "restrained": "attacker:Restrained",
    "blinded": "attacker:Blinded",
    "grappled": "attacker:Grappled",
}
_TARGET_ADVANTAGE_REASONS: dict[str, AdvantageSource] = {
    "prone": "target:Prone",
    "restrained": "target:Restrained",
    "blinded": "target:Blinded",
    "paralyzed": "target:Paralyzed",
    "unconscious": "target:Unconscious",
    "petrified": "target:Petrified",
    "stunned": "target:Stunned",
}
_TARGET_DISADVANTAGE_REASONS: dict[str, AdvantageSource] = {
    "prone": "target:Prone",
    "invisible": "target:Invisible",
    "unconscious": "target:Unconscious",
}


def _attack_roll_sources(
    activity: AttackActivity,
    ctx: ActivityResolutionContext,
    target: Combatant | None,
    weapon: Weapon | None,
    *,
    distance_ft: int | None,
    target_conditions: list[str],
    governing_ability: str | None,
    heavy_disadvantage: bool,
) -> tuple[AdvantageSources, bool]:
    """Collect advantage / disadvantage for one roll against a target or cell.

    ``None`` denotes a legal blind-position attack at an empty cell. It keeps
    attacker and range causes but never reads target-owned facts or invents a
    creature. For a creature this is the per-target half of
    ``resolve_attack`` (source ORDER is load-bearing: it is the order
    ``AttackRolled.sources`` reports). Returns the typed sources plus the
    target-keyed Vex flag (which ``resolve_attack`` ALSO feeds into the
    Sneak Attack trigger). Split out (C15 Task 7) so the Cleave chain rolls
    its second attack through the exact same source geometry — for the
    chain's candidate the per-target maps (cover / help / vex / dodge /
    range) simply hold no entry, and its conditions are read off the
    ``Combatant`` directly by the caller.
    """
    # Evaluate each distinct condition once using the same bound predicate as
    # the roll. This preserves every applicable cause without stacking its mode.
    adv_sources: list[AdvantageSource] = []
    dis_sources: list[AdvantageSource] = []
    target_id = target.entity_id if target is not None else ""
    flag_sources = attack_effect_sources(ctx, target_id, governing_ability)
    adv_sources.extend(flag_sources.advantage)
    dis_sources.extend(flag_sources.disadvantage)
    if target is not None and ctx.target_visual_attack_advantage.get(target_id):
        adv_sources.append("effect")
    for name, grants_advantage, imposes_disadvantage in condition_attack_source_modes(
        ctx.attacker_conditions,
        side="attacker",
        grappler_id=ctx.attacker_grappler_id,
        target_id=target_id,
        invisibility_pierced=ctx.attacker_invisibility_pierced_by.get(target_id, False),
        fear_source_in_sight=ctx.attacker_fear_source_in_sight,
    ):
        if grants_advantage and not (target is None and name == "invisible"):
            adv_sources.append(
                "attacker:Invisible" if name == "invisible" else "condition:attacker"
            )
        if imposes_disadvantage:
            dis_sources.append(_ATTACKER_DISADVANTAGE_REASONS.get(name, "condition:attacker"))
    if target is not None:
        for name, grants_advantage, imposes_disadvantage in condition_attack_source_modes(
            target_conditions,
            side="target",
            distance_ft=distance_ft,
            invisibility_pierced=ctx.target_invisibility_pierced.get(target_id, False),
        ):
            if grants_advantage:
                adv_sources.append(_TARGET_ADVANTAGE_REASONS.get(name, "condition:target"))
            if imposes_disadvantage:
                dis_sources.append(_TARGET_DISADVANTAGE_REASONS.get(name, "condition:target"))
    # C16b — SRD 5.2 "Unseen Attackers and Targets": "When you make an
    # attack roll against a target you can't see, you have Disadvantage";
    # "When a creature can't see you, you have Advantage on attack rolls
    # against it." Both present cancel to normal in ``resolve_mode``.
    if target is not None and ctx.attacker_unseen_by.get(target_id):
        adv_sources.append("unseen")
    if target is None or ctx.target_unseen.get(target_id):
        dis_sources.append("unseen")
    # SRD 5.2 §Actions in Combat — Dodge: "any attack roll made against
    # you has Disadvantage if you can see the attacker". The "can see
    # the attacker" conjunct now lives in ``target_dodging`` itself —
    # the orchestrator ANDs ``_dodge_benefit_active`` (SRD loss clause:
    # Incapacitated / Speed 0) with ``_combatant_can_see(live, target,
    # attacker)`` before this resolver ever sees the flag (C16b).
    if target is not None and ctx.target_dodging.get(target_id):
        dis_sources.append("dodge")
    # SRD 5.2 §Range — "Your attack roll has Disadvantage when your
    # target is beyond normal range" (a target beyond a weapon's LONG
    # range is illegal and never reaches this resolver at all — gated
    # upstream, ``_pc_attack_out_of_range``). Pre-resolved per-target by
    # the orchestrator (``_target_beyond_normal_range_map``).
    if ctx.target_beyond_normal_range.get(target_id):
        dis_sources.append("range:long")
    # SRD 5.2 "Ranged Attacks in Close Combat" (C15 Task 3): "you have
    # Disadvantage on the roll if you are within 5 feet of an enemy who
    # can see you and doesn't have the Incapacitated condition." The
    # spatial/incapacitated/vision predicate is pre-resolved orchestrator
    # -side (``_hostile_adjacent_to_attacker``). A stat-block weapon attack
    # has no Weapon object; its typed activity supplies the ranged kind.
    if (
        ctx.attacker_ranged_in_melee
        and (
            _attack_is_effectively_ranged(weapon, distance_ft)
            or (
                weapon is None
                and ctx.stat_block_magnitudes is not None
                and activity.attack.type.value == "ranged"
                and activity.attack.type.classification == "weapon"
            )
        )
    ) or (
        ctx.attacker_ranged_spell_in_melee
        and _attack_origin(ctx) == "spell"
        and _is_ranged_spell_attack(activity, weapon)
    ):
        dis_sources.append("ranged_in_melee")
    # SRD 5.2 Heavy is an equipment property, not a creature trait.
    # Ability-invariant per attack, computed once above.
    if heavy_disadvantage:
        dis_sources.append("weapon:Heavy")
    # SRD 5.2 §Actions in Combat — Help, Assist an Attack Roll: "giving
    # Advantage to the next attack roll by one of your allies against
    # that enemy". ``target_help_advantage`` is already gated to an
    # ally-of-this-attacker grant (orchestrator-side); the one-use pop
    # happens after resolution regardless of hit/miss/cancellation — see
    # ``target_help_advantage`` docstring.
    if target is not None and ctx.target_help_advantage.get(target_id):
        adv_sources.append("help")
    # SRD 5.2 §Weapon Mastery — Vex (C15 Task 6): "you have Advantage on
    # your next attack roll against that creature". No dedicated
    # Preserve this mastery separately from other trait grants. The legacy
    # flattened event projection still uses its historical ``trait`` label.
    # ``target_attacker_has_advantage`` (below) folds this into the SAME
    # boolean ``sneak_attack_triggers`` reads, so a vex-advantaged Rogue
    # swing can Sneak Attack.
    target_vex_advantage = bool(target is not None and ctx.attacker_vex_advantage.get(target_id))
    if target_vex_advantage:
        adv_sources.append("trait:Vex")
    # SRD 5.2 §Weapon Mastery — Sap (C15 Task 6): "that creature has
    # Disadvantage on its next attack roll". Per-ATTACKER (the acting
    # caster may itself be sapped); reuses the existing trait source.
    if ctx.attacker_sapped:
        dis_sources.append("trait:Sap")
    # C18 §Monster action economy — SRD 5.2 stat-block trait "Pack
    # Tactics": "Advantage on an attack roll against a creature if at
    # least one of the [monster]'s allies is within 5 feet of the
    # creature and the ally doesn't have the Incapacitated condition."
    # The geometry/Incapacitated predicate is PRE-RESOLVED per-target by
    # the orchestrator (``_pack_tactics_map``); this pure resolver only
    # gates it on the attacker actually carrying the trait. Reuses the
    # SAME "trait" token as Sap/Vex (no dedicated
    # ``AdvantageSource`` for this trait).
    if (
        MonsterTraitMechanic.PACK_TACTICS in ctx.caster.trait_mechanics
        and target is not None
        and ctx.pack_tactics_ally_adjacent.get(target_id)
    ):
        adv_sources.append("trait:PackTactics")
    # C18 §Monster action economy — SRD 5.2 stat-block trait "Sunlight
    # Sensitivity" (bundled corpus text): "While in sunlight, the monster
    # has Disadvantage on ability checks and attack rolls." This is the
    # attack-roll half (ability checks are not modelled — BACKLOG). Scene-
    # wide flag PRE-RESOLVED by the orchestrator (``live.scene_sunlight``);
    # gated on the attacker actually carrying the trait.
    if (
        MonsterTraitMechanic.SUNLIGHT_SENSITIVITY in ctx.caster.trait_mechanics
        and ctx.attacker_in_sunlight
    ):
        dis_sources.append("trait:SunlightSensitivity")
    # Exact repeated rule labels collapse; distinct trait causes remain.
    return (
        AdvantageSources(
            advantage=tuple(_dedupe_preserve_order(adv_sources)),
            disadvantage=tuple(_dedupe_preserve_order(dis_sources)),
        ),
        target_vex_advantage,
    )


def _dedupe_preserve_order(sources: list[AdvantageSource]) -> list[AdvantageSource]:
    """Drop repeated identical rule labels while preserving distinct causes."""
    seen: set[AdvantageSource] = set()
    deduped: list[AdvantageSource] = []
    for source in sources:
        if source not in seen:
            seen.add(source)
            deduped.append(source)
    return deduped


# ── attacker advantage / Sneak Attack production ─────────────────────────────


def attacker_advantage_flags(ctx: ActivityResolutionContext) -> tuple[bool, bool]:
    """Read the attacker's ``flags.advantage/disadvantage.attack`` override changes.

    SRD §Advantage and Disadvantage. Mirrors the attacker-flag half of
    ``rules/combat.py``'s reconciliation: an ``override``-mode change with value
    ``True`` on an effect the CASTER carries flips the corresponding flag. Only
    the caster's own effects count here (target-side Faerie-Fire production is
    deferred — see the migration note); an absent/empty ``active_effects`` yields
    ``(False, False)`` (``normal``), byte-identical to the prior hardcode.
    """
    flags = _active_attack_flags(ctx, ctx.caster.entity_id)
    has_advantage = "flags.advantage.attack" in flags
    has_disadvantage = "flags.disadvantage.attack" in flags
    # Both present cancel to normal (the legacy evaluator ``reconcile_adv``).
    if has_advantage and has_disadvantage:
        return False, False
    return has_advantage, has_disadvantage


def _active_attack_flags(ctx: ActivityResolutionContext, actor_id: str) -> set[str]:
    """Collect attack qualification flags supplied by active effects."""
    effects = (
        ctx.attack_active_effects(actor_id)
        if ctx.attack_active_effects is not None
        else ctx.active_effects
    )
    return {
        change.key
        for effect in effects
        if effect.target_id == actor_id and not effect.disabled
        for change in effect.changes
        if change.mode == "override" and (change.value is True or change.value == "true")
    }


def attack_effect_sources(
    ctx: ActivityResolutionContext, target_id: str, governing_ability: str | None
) -> AdvantageSources:
    """Project each applicable attack flag key without consuming a grant.

    Distinct rule keys remain separate directional causes even when they yield
    the same mode. Instance-level identity is still owned by the effect list;
    this projection does not invent an instance ID for its legacy flag token.
    """
    attacker_flags = _active_attack_flags(ctx, ctx.caster.entity_id)
    target_flags = _active_attack_flags(ctx, target_id) if target_id else set()
    advantage: list[AdvantageSource] = []
    if "flags.advantage.attack" in attacker_flags:
        advantage.append("flag:AttackerAttack")
    if governing_ability == "str" and "flags.advantage.attack.strength" in attacker_flags:
        advantage.append("flag:AttackerStrengthAttack")
    if "flags.advantage.attack_against" in target_flags:
        advantage.append("flag:TargetAttackAgainst")
    return AdvantageSources(
        advantage=tuple(advantage),
        disadvantage=("flag:AttackerDisadvantage",)
        if "flags.disadvantage.attack" in attacker_flags
        else (),
    )


def sneak_attack_dice(ctx: ActivityResolutionContext) -> str | None:
    """The caster's Sneak Attack extra-damage dice expression, if granted.

    SRD §Sneak Attack (Rogue): the feature's ``damage.parts[0]`` formula is
    ``@scale.<class>.sneak-attack`` (``"3d6"`` at Rogue level 5). The
    orchestrator pre-resolves that ``@scale`` token into ``ctx.scale_values``
    at the build-party seam (loader access there); this pure resolver reads the
    already-resolved dice STRING keyed ``"<class>.sneak-attack"``. Absent ⇒ the
    caster has no Sneak Attack (``None``, no rider).
    """
    for key, value in ctx.scale_values.items():
        if key.endswith(".sneak-attack") and isinstance(value, str) and value:
            return value
    return None


def sneak_attack_triggers(
    ctx: ActivityResolutionContext,
    weapon: Weapon | None,
    target: Combatant,
    *,
    attacker_has_advantage: bool,
    attacker_has_disadvantage: bool,
) -> bool:
    """SRD §Sneak Attack trigger: a Finesse-or-Ranged weapon hit made with
    Advantage, OR (the ally-adjacent alternative) an ally within 5 ft of the
    target who is not Incapacitated while the attacker is not at Disadvantage.

    The ally-adjacent spatial predicate is evaluated orchestrator-side (a new
    consumer of ``spatial.py``) and delivered as the per-target
    ``ctx.sneak_attack_ally_adjacent`` flag; this pure resolver only reads it.
    A spell attack (no weapon) never qualifies.
    """
    if weapon is None:
        return False
    is_finesse = WeaponProperty.FINESSE in weapon.properties
    is_ranged = weapon.weapon_category in _RANGED_CATEGORIES
    if not (is_finesse or is_ranged):
        return False
    if attacker_has_advantage:
        return True
    # Ally-adjacent alternative: an adjacent, non-Incapacitated ally (computed
    # orchestrator-side) while the attacker is not at Disadvantage.
    ally_adjacent = bool(ctx.sneak_attack_ally_adjacent.get(target.entity_id))
    return ally_adjacent and not attacker_has_disadvantage


# ── attack-bonus resolution ──────────────────────────────────────────────────


def _is_monk_weapon(weapon: Weapon | None) -> bool:
    """SRD 5.2 Martial Arts — "Monk weapons, which are the following: Simple
    Melee weapons; Martial Melee weapons that have the Light property". The
    corpus files the Unarmed Strike as a Simple Melee weapon."""
    if weapon is None:
        return False
    if weapon.weapon_category == "simple_melee":
        return True
    return weapon.weapon_category == "martial_melee" and WeaponProperty.LIGHT in weapon.properties


def _martial_arts_applies(ctx: ActivityResolutionContext, weapon: Weapon | None) -> bool:
    """Check whether the supplied attack meets Martial Arts prerequisites."""
    return ctx.martial_arts and _is_monk_weapon(weapon)


def _governing_ability(
    activity: AttackActivity, ctx: ActivityResolutionContext, weapon: Weapon | None
) -> str | None:
    """The ability that governs the attack roll and base weapon damage.

    Resolution order (Foundry stores ``""`` and resolves the default at runtime):

    0. Martial Arts (Dexterous Attacks) active for an Unarmed Strike or a Monk
       weapon → the better of STR/DEX, ties keeping STR (as for Finesse).
    1. ``attack.ability`` when set (non-empty) → use it verbatim.
    2. else if a ``weapon`` is supplied → the weapon's SRD default ability
       (``_weapon_default_ability``): a melee non-finesse weapon uses STR, a
       ranged weapon uses DEX, and a finesse weapon uses whichever of STR/DEX
       has the higher modifier.
    3. else under a stat-block carrier (``ctx.stat_block_magnitudes``, C21) →
       DEX for a ranged attack, STR otherwise;
    4. else (a spell attack with no weapon) → the caster's spellcasting ability.

    ``None`` only when neither a weapon nor a spellcasting ability is available
    (a flat attack needs no ability and simply contributes a +0 mod).
    """
    if _martial_arts_applies(ctx, weapon):
        # Dexterous Attacks: DEX instead of STR — the Unarmed Strike's own
        # ``attack.ability`` is "str"; ties keep STR, as for Finesse.
        return "dex" if ctx.ability_mod("dex") > ctx.ability_mod("str") else "str"
    if activity.attack.ability:
        return activity.attack.ability
    if weapon is not None:
        return _weapon_default_ability(weapon, ctx)
    if ctx.stat_block_magnitudes is not None and ctx.base_spell_level is None:
        # A stat-block natural weapon (C21: a transformed creature's form).
        # Foundry gives an attack with no ability of its own the weapon's
        # default: DEX for a ranged attack, STR otherwise.
        return "dex" if activity.attack.type.value == "ranged" else "str"
    return ctx.spellcasting_ability


# Foundry ``weapon_category`` values that are ranged (DEX-governed by default).
_RANGED_CATEGORIES = frozenset({"simple_ranged", "martial_ranged"})


def _is_melee_weapon(weapon: Weapon | None) -> bool:
    """True iff ``weapon`` is a melee weapon (Foundry mwak scope).

    A melee weapon attack is the scope of ``system.bonuses.mwak.damage`` (Rage's
    Rage Damage). A spell attack (no weapon) and a ranged weapon are excluded.
    """
    return weapon is not None and weapon.weapon_category not in _RANGED_CATEGORIES


def _is_ranged_weapon(weapon: Weapon | None) -> bool:
    """True iff ``weapon`` is a ranged weapon (Foundry rwak scope).

    The ranged analog of ``_is_melee_weapon`` — the scope of
    ``system.bonuses.rwak.damage`` .
    """
    return weapon is not None and weapon.weapon_category in _RANGED_CATEGORIES


def _attack_is_effectively_ranged(weapon: Weapon | None, distance_ft: int | None) -> bool:
    """SRD 5.2 "Ranged Attacks in Close Combat" — is THIS attack, against
    THIS target, a ranged attack?

    A ranged-category weapon (bow/crossbow) always qualifies. A melee
    weapon carrying the Thrown property becomes a ranged attack only once
    it's actually being THROWN — i.e. the target is beyond the weapon's
    melee reach (5 ft, or 10 ft with the Reach property) — mirroring the
    orchestrator's range-tier split (``_weapon_attack_range_ft``): within
    reach it's an ordinary melee swing (never penalized here), beyond reach
    it's a thrown ranged attack. The caller checks a ranged spell activity
    separately using its explicit attack origin.
    """
    if weapon is None:
        return False
    if weapon.weapon_category in _RANGED_CATEGORIES:
        return True
    if WeaponProperty.THROWN not in weapon.properties:
        return False
    reach = 10 if WeaponProperty.REACH in weapon.properties else 5
    return distance_ft is not None and distance_ft > reach


def _weapon_heavy_disadvantage(weapon: Weapon | None, caster: Combatant) -> bool:
    """SRD 5.2 Heavy: "You have Disadvantage on attack rolls with a Heavy
    weapon if it's a Melee weapon and your Strength score isn't at least 13
    or if it's a Ranged weapon and your Dexterity score isn't at least 13."

    Ability-score-invariant per attack (unlike ``_attack_is_effectively_
    ranged``, this does not vary per target): a melee weapon with Thrown
    stays STR-gated even when thrown at range (SRD §Thrown — same ability
    as a melee attack with that weapon). The caller records
    ``weapon:Heavy`` as its source.
    """
    if weapon is None or WeaponProperty.HEAVY not in weapon.properties:
        return False
    governing_score = (
        caster.dexterity if weapon.weapon_category in _RANGED_CATEGORIES else caster.strength
    )
    return governing_score < 13


def _is_melee_spell_attack(activity: AttackActivity, weapon: Weapon | None) -> bool:
    """True iff this is a melee SPELL attack (Foundry msak scope: no weapon,
    ``attack.type.value == "melee"`` — e.g. Shocking Grasp)."""
    return weapon is None and activity.attack.type.value == "melee"


def _is_ranged_spell_attack(activity: AttackActivity, weapon: Weapon | None) -> bool:
    """True iff this is a ranged SPELL attack (Foundry rsak scope: no weapon,
    ``attack.type.value == "ranged"`` — e.g. Fire Bolt)."""
    return weapon is None and activity.attack.type.value == "ranged"


def _weapon_default_ability(weapon: Weapon, ctx: ActivityResolutionContext) -> str:
    """SRD default attack/damage ability for a weapon with no explicit ability.

    * ranged weapon (``weapon_category`` in the ranged set) → DEX.
    * finesse weapon (the ``finesse`` ``WeaponProperty``) → the better of the
      caster's STR/DEX modifier (SRD §Finesse: the wielder chooses).
    * otherwise (melee non-finesse) → STR.

    A weapon that is both ranged AND finesse (none in the SRD corpus, but the
    schema permits it) takes the finesse better-of branch, matching SRD intent
    that finesse always grants the STR/DEX choice.
    """
    if WeaponProperty.FINESSE in weapon.properties:
        return "str" if ctx.ability_mod("str") >= ctx.ability_mod("dex") else "dex"
    if weapon.weapon_category in _RANGED_CATEGORIES:
        return "dex"
    return "str"


def _attack_bonus(
    activity: AttackActivity,
    ctx: ActivityResolutionContext,
    weapon: Weapon | None,
    governing_ability: str | None,
) -> int:
    """Compute the to-hit modifier added to the natural d20.

    Flat attacks use the parsed ``attack.bonus`` formula alone. Otherwise the
    governing ability mod, proficiency (when proficient), the parsed
    ``attack.bonus`` formula, and the weapon's ``magical_bonus`` are summed.

    A cast wrapper's fixed challenge override (``ctx.attack_bonus_override``)
    bypasses all of that — a scroll/item to-hit (Circlet of Blasting +5) is used
    verbatim, since the item carries its own attack bonus, not the wielder's.
    """
    if ctx.attack_bonus_override is not None:
        return ctx.attack_bonus_override
    flat_formula = _resolve_flat_bonus(activity, ctx, governing_ability)
    if activity.attack.flat:
        return flat_formula

    bonus = flat_formula
    if governing_ability is not None:
        bonus += ctx.ability_mod(governing_ability)
    if ctx.is_proficient_attack:
        bonus += ctx.caster_proficiency_bonus
    if weapon is not None:
        bonus += weapon.magical_bonus
    return bonus


def _attack_roll_flat_bonus(
    activity: AttackActivity,
    ctx: ActivityResolutionContext,
    weapon: Weapon | None,
    governing_ability: str | None,
) -> int:
    """Sum the fixed d20 modifier used by execution and exact preview."""
    return (
        _attack_bonus(activity, ctx, weapon, governing_ability)
        + ctx.d20_test_penalty.get(ctx.caster.entity_id, 0)
        + _fighting_style_attack_bonus(ctx, weapon)
        + ctx.weapon_enchantment_to_hit
    )


def _resolve_flat_bonus(
    activity: AttackActivity, ctx: ActivityResolutionContext, governing_ability: str | None
) -> int:
    """Resolve roll-data tokens in ``attack.bonus`` and fold it to an int.

    The bonus is a flat formula (canonical attacks ship it empty; magic weapons
    like the Mace of Smiting ship ``"2"``). It may carry ``@``-tokens, resolved
    against the governing ability before the seeded eval.
    """
    formula = activity.attack.bonus
    if not formula:
        return 0
    resolved = resolve_roll_data(formula, ctx, ability=governing_ability)
    return roll_expr(resolved, ctx.rng)


# ── natural d20 + hit/crit/miss ──────────────────────────────────────────────


def _forced_d20(ctx: ActivityResolutionContext, target_index: int) -> int | None:
    """The ``variables["force_d20"]`` determinism seam, or ``None``.

    A TEST hook scoped to the FIRST target only (``target_index == 0``); every
    other target rolls live off ``ctx.rng`` so a forced value never silently
    reuses one kept d20 across a multi-target attack.
    """
    forced = ctx.variables.get("force_d20")
    if forced is not None and target_index == 0:
        return int(forced)
    return None


def _resolve_hit_outcome(
    natural: int,
    total: int,
    target_ac: int,
    activity: AttackActivity,
    *,
    auto_crit_on_hit: bool = False,
) -> tuple[bool, bool]:
    """Derive ``(is_crit, is_hit)`` per SRD §Rolling 1 or 20 / §Making an Attack.

    Precedence: a natural 1 is ALWAYS an auto-miss (and never a crit), even when a
    degenerate ``critical.threshold`` of 1 would otherwise classify it as a crit —
    the SRD nat-1 rule wins. Then natural ≥ crit threshold
    (``attack.critical.threshold or 20``) → crit + hit; else ``total >= AC``, and
    a hit is upgraded to a crit when ``auto_crit_on_hit`` (SRD 5.2 Paralyzed /
    Unconscious: "Any attack roll that hits you is a Critical Hit if the attacker
    is within 5 feet of you").
    """
    outcome = resolve_attack_hit(
        natural,
        total,
        target_ac,
        critical_threshold=activity.attack.critical.threshold or 20,
        auto_crit_on_hit=auto_crit_on_hit,
    )
    return outcome.is_crit, outcome.is_hit


# ── on-hit damage ────────────────────────────────────────────────────────────

# SRD 5.2 Great Weapon Fighting: "you can treat any 1 or 2 on a damage die as a 3".
_GREAT_WEAPON_FIGHTING_FLOOR: Final = 3


def _great_weapon_fighting_floor(
    ctx: ActivityResolutionContext, weapon: Weapon | None
) -> int | None:
    """The damage-die floor for this swing, or ``None``. SRD 5.2 Great Weapon
    Fighting: "When you roll damage for an attack you make with a Melee weapon
    that you are holding with two hands ... The weapon must have the Two-Handed
    or Versatile property to gain this benefit." A Versatile weapon counts only
    under the declared two-handed melee grip (``ctx.use_versatile_damage``). A
    Shield occupies a hand, so no weapon is held with two while one is
    equipped."""
    if (
        weapon is None
        or "great-weapon-fighting" not in ctx.caster.fighting_styles
        or not _is_melee_weapon(weapon)
        or ctx.caster.shield_equipped
    ):
        return None
    two_hands = WeaponProperty.TWO_HANDED in weapon.properties or (
        WeaponProperty.VERSATILE in weapon.properties and ctx.use_versatile_damage
    )
    return _GREAT_WEAPON_FIGHTING_FLOOR if two_hands else None


def _attack_rider_plan(
    activity: AttackActivity,
    ctx: ActivityResolutionContext,
    target: Combatant,
    weapon: Weapon | None,
    governing_ability: str | None,
    *,
    is_crit: bool,
    sources: AdvantageSources,
    advantage_mode: AdvantageMode,
) -> AttackResolutionContext:
    """Prepare the requested attack rider choices for this resolution context."""
    damage_types: list[str] = []
    if activity.damage.include_base and weapon is not None:
        parts = (
            [weapon.versatile_damage]
            if ctx.use_versatile_damage and weapon.versatile_damage is not None
            else weapon.damage_parts
        )
        damage_types.extend(part.damage_type for part in parts)
    for part in _stat_block_damage_parts(activity, ctx, weapon):
        damage_type = _part_type(part, activity.id, ctx)
        if damage_type is not None:
            damage_types.append(damage_type)
    dice = sneak_attack_dice(ctx)
    match = _SINGLE_DIE_RE.fullmatch(dice) if dice else None
    dice_count = int(match.group(1) or 1) if match else 0
    eligible = dice_count > 0 and sneak_attack_triggers(
        ctx,
        weapon,
        target,
        attacker_has_advantage=advantage_mode == "advantage",
        attacker_has_disadvantage=advantage_mode == "disadvantage",
    )
    will_fire = (
        eligible
        and bool(damage_types)
        and damage_type_can_apply(target, damage_types[0], ctx)
        and not ctx.sneak_attack_spent.get(ctx.caster.entity_id, False)
    )
    return AttackResolutionContext(
        attacker_id=ctx.caster.entity_id,
        target_id=target.entity_id,
        source_activity_id=activity.id,
        weapon_slug=weapon.slug if weapon is not None else None,
        weapon_category=weapon.weapon_category if weapon is not None else None,
        unarmed=weapon is not None and weapon.slug == "unarmed-strike",
        governing_ability=governing_ability,
        advantage_mode=advantage_mode,
        advantage_sources=sources.advantage,
        disadvantage_sources=sources.disadvantage,
        is_hit=True,
        is_crit=is_crit,
        attack_origin=_attack_origin(ctx),
        turn_serial=ctx.turn_serial,
        sneak_eligible=eligible,
        sneak_will_fire=will_fire,
        sneak_dice_count=dice_count,
        remaining_sneak_dice_count=dice_count if will_fire else 0,
        damage_types=tuple(dict.fromkeys(damage_types)),
        monk_weapon=_is_monk_weapon(weapon),
        target_size=target.creature_size,
    )


def _apply_on_hit_damage(
    activity: AttackActivity,
    ctx: ActivityResolutionContext,
    target: Combatant,
    weapon: Weapon | None,
    governing_ability: str | None,
    *,
    is_crit: bool,
    sources: AdvantageSources,
    advantage_mode: AdvantageMode,
    source_id_override: str | None = None,
) -> int:
    """Roll base weapon damage + activity parts for one hit target and apply.

    ``source_id_override`` (C15 Task 7) replaces the default attribution below
    — the Cleave chain passes ``"mastery:cleave"`` so its ``DamageApplied``
    is distinguishable from the main weapon hit.

    Sets ``variables["in_crit"]`` for the duration of this target's damage rolls so
    the shared dice helper doubles dice on a crit, then restores the prior value so
    the signal never leaks to a sibling target or a later caller (mirrors
    ``effects/attack.py:_recurse_hit`` push/pop discipline).

    Returns the total (post-modifier) damage actually dealt to ``target``
    (``apply_damage``'s return) — C15 Task 6 (Vex) needs this to gate its
    on-hit proc on damage actually landing, not merely a hit.
    """
    plan = _attack_rider_plan(
        activity,
        ctx,
        target,
        weapon,
        governing_ability,
        is_crit=is_crit,
        sources=sources,
        advantage_mode=advantage_mode,
    )
    plan = _prepare_attack_rider(ctx, plan)
    previous = ctx.variables.get(_IN_CRIT)
    if is_crit:
        ctx.variables[_IN_CRIT] = 1
    total_dealt = 0
    try:
        die_floor = _great_weapon_fighting_floor(ctx, weapon)
        by_type: dict[str, int] = defaultdict(int)
        first_type: str | None = None

        if activity.damage.include_base and weapon is not None:
            first_type = _roll_base_weapon_damage(
                weapon, ctx, by_type, governing_ability, is_crit=is_crit, die_floor=die_floor
            )

        for part in _stat_block_damage_parts(activity, ctx, weapon):
            damage_type = _part_type(part, activity.id, ctx)
            if damage_type is None:
                continue
            if first_type is None:
                first_type = damage_type
            resolved = resolve_damage_block(part, ctx, ability=governing_ability)
            by_type[damage_type] += roll_damage_part(
                resolved,
                ctx.rng,
                crit=is_crit,
                die_floor=die_floor,
                character_level=ctx.caster_level,
                slot_level=ctx.slot_level,
                base_level=ctx.base_spell_level,
            )

        if is_crit and activity.damage.critical.bonus and first_type is not None:
            by_type[first_type] += _resolve_critical_bonus(
                activity.damage.critical.bonus, ctx, governing_ability
            )

        # SRD §Rage / Foundry ``system.bonuses.mwak.damage`` — a melee weapon
        # attack damage bonus (Rage's +2 at L5) the caster carries as an active
        # effect, folded into the ``passive_melee_damage_bonus`` sidecar by the
        # orchestrator. Add it once to the first damage type, MELEE WEAPON only
        # (a weapon present that is not a ranged category) — never ranged or
        # spell. Rolled through ``ctx.rng`` so a dice-valued bonus lands in the
        # same seed stream (numeric bonuses are seed-inert).
        if first_type is not None and _is_melee_weapon(weapon):
            melee_bonus_expr = ctx.passive_melee_damage_bonus.get(ctx.caster.entity_id)
            if melee_bonus_expr:
                by_type[first_type] += roll_expr(melee_bonus_expr, ctx.rng)

        # / Foundry ``system.bonuses.rwak.damage`` — a ranged weapon
        # attack damage bonus, the ranged analog of the melee-only bonus just
        # above. Add it once to the first damage type, RANGED WEAPON only.
        if first_type is not None and _is_ranged_weapon(weapon):
            ranged_bonus_expr = ctx.passive_ranged_damage_bonus.get(ctx.caster.entity_id)
            if ranged_bonus_expr:
                by_type[first_type] += roll_expr(ranged_bonus_expr, ctx.rng)

        # Foundry ``system.bonuses.msak.damage`` / ``system.bonuses.rsak.damage``
        # — melee / ranged SPELL-attack damage bonuses (e.g. Shocking Grasp /
        # Fire Bolt). No weapon is present for a spell attack; gate on the
        # activity's own melee/ranged classification instead.
        if first_type is not None and _is_melee_spell_attack(activity, weapon):
            melee_spell_bonus_expr = ctx.passive_melee_spell_damage_bonus.get(ctx.caster.entity_id)
            if melee_spell_bonus_expr:
                by_type[first_type] += roll_expr(melee_spell_bonus_expr, ctx.rng)
        if first_type is not None and _is_ranged_spell_attack(activity, weapon):
            ranged_spell_bonus_expr = ctx.passive_ranged_spell_damage_bonus.get(
                ctx.caster.entity_id
            )
            if ranged_spell_bonus_expr:
                by_type[first_type] += roll_expr(ranged_spell_bonus_expr, ctx.rng)

        # SRD §Making an Attack / §Magic Items — a magic weapon's bonus
        # applies to BOTH the attack roll and the damage roll made with it.
        # Folded into the ``passive_weapon_damage_bonus`` sidecar by the
        # orchestrator (action-type-tagged so it never leaks into spell
        # attacks). Applies to ANY weapon swing (melee or ranged), unlike the
        # Rage-only melee bonus above. Add it once to the first damage type,
        # rolled through ``ctx.rng`` so a dice-valued bonus lands in the same
        # seed stream.
        if first_type is not None and weapon is not None:
            weapon_bonus_expr = ctx.passive_weapon_damage_bonus.get(ctx.caster.entity_id)
            if weapon_bonus_expr:
                by_type[first_type] += roll_expr(weapon_bonus_expr, ctx.rng)

        # The authoritative plan is prepared once before any damage die. Dice
        # sacrificed to options are removed before critical-hit doubling.
        if plan.sneak_will_fire and first_type is not None and plan.remaining_sneak_dice_count:
            sneak_dice = sneak_attack_dice(ctx)
            assert sneak_dice is not None
            match = _SINGLE_DIE_RE.fullmatch(sneak_dice)
            assert match is not None
            expression = f"{plan.remaining_sneak_dice_count}d{match.group(2)}"
            by_type[first_type] += roll_expr(expression, ctx.rng, crit=is_crit)

        _roll_damage_contributions(ctx, plan, by_type, first_type)

        damage_ctx = _sneak_damage_context(ctx, plan, first_type)

        # spell-delivered attack rolls are magical too (spells are magical effects)
        total_dealt = apply_damage(
            target,
            dict(by_type),
            damage_ctx,
            magical=(weapon is not None and weapon.magical) or ctx.base_spell_level is not None,
            source_id=(
                source_id_override
                or ctx.activity_source_id
                or _damage_source_id(activity, weapon, None)
            ),
            is_crit=is_crit,
        )
    finally:
        if is_crit:
            if previous is None:
                ctx.variables.pop(_IN_CRIT, None)
            else:
                ctx.variables[_IN_CRIT] = previous
    request_forced_movement(activity, ctx, target.entity_id, trigger="hit")
    if ctx.attack_rider_resolved is not None:
        ctx.attack_rider_resolved(replace(plan, damage_dealt=total_dealt))
    return total_dealt


def _prepare_attack_rider(
    ctx: ActivityResolutionContext, plan: AttackResolutionContext
) -> AttackResolutionContext:
    """Validate and prepare the rider before resolving the attack."""
    prepared = ctx.attack_rider_prepare(plan) if ctx.attack_rider_prepare is not None else 0
    preparation = (
        prepared
        if isinstance(prepared, AttackRiderPreparation)
        else AttackRiderPreparation(sneak_dice_sacrificed=prepared)
    )
    sacrificed = preparation.sneak_dice_sacrificed
    if (
        isinstance(sacrificed, bool)
        or not isinstance(sacrificed, int)
        or sacrificed < 0
        or sacrificed > plan.sneak_dice_count
        or (sacrificed and not plan.sneak_will_fire)
    ):
        raise ValueError("attack rider returned an invalid Sneak Attack dice sacrifice")
    return replace(
        plan,
        sneak_dice_sacrificed=sacrificed,
        remaining_sneak_dice_count=(plan.sneak_dice_count - sacrificed)
        if plan.sneak_will_fire
        else 0,
        damage_contributions=preparation.damage_contributions,
    )


def _roll_damage_contributions(
    ctx: ActivityResolutionContext,
    plan: AttackResolutionContext,
    by_type: dict[str, int],
    inherited_type: str | None,
) -> None:
    """Fold canonical rider parts into the same authoritative hit instance."""
    groups: set[str] = set()
    for contribution in plan.damage_contributions:
        group = contribution.shared_damage_group
        if group is not None:
            if group in groups:
                continue
            groups.add(group)
        activity = contribution.activity
        is_crit = plan.is_crit and activity.damage.critical.allow
        first_type: str | None = None
        for part in activity.damage.parts:
            damage_type = (
                inherited_type
                if contribution.inherit_damage_type
                else _part_type(part, activity.id, ctx)
            )
            if damage_type is None:
                raise ValueError("attack rider damage requires a resolved damage type")
            first_type = first_type or damage_type
            resolved = resolve_damage_block(part, ctx, ability=plan.governing_ability)
            by_type[damage_type] = by_type.get(damage_type, 0) + roll_damage_part(
                resolved,
                ctx.rng,
                crit=is_crit,
                character_level=ctx.caster_level,
                slot_level=ctx.slot_level,
                base_level=ctx.base_spell_level,
            )
        if is_crit and activity.damage.critical.bonus and first_type is not None:
            by_type[first_type] += _resolve_critical_bonus(
                activity.damage.critical.bonus, ctx, plan.governing_ability
            )


def _sneak_damage_context(
    ctx: ActivityResolutionContext, plan: AttackResolutionContext, damage_type: str | None
) -> ActivityResolutionContext:
    """Build the damage context for an admitted Sneak Attack rider."""
    if not plan.sneak_will_fire:
        return ctx
    landed = False

    def observe_damage(event: CombatEvent) -> None:
        """Forward damage evidence to the active resolution observer."""
        nonlocal landed
        if (
            isinstance(event, DamageApplied)
            and event.target_id == plan.target_id
            and event.damage_type == damage_type
            and event.amount > 0
        ):
            landed = True
        ctx.event_emitter(event)

    def complete_damage(instance: DamageInstanceContext) -> None:
        """Notify the context that this damage instance has finished."""
        if landed or plan.sneak_dice_sacrificed:
            ctx.sneak_attack_spent[plan.attacker_id] = True
            if ctx.sneak_attack_commit is not None:
                ctx.sneak_attack_commit(plan.attacker_id, plan.target_id)
        if ctx.damage_instance_resolved is not None:
            ctx.damage_instance_resolved(instance)

    return replace(ctx, event_emitter=observe_damage, damage_instance_resolved=complete_damage)


def _stat_block_damage_parts(
    activity: AttackActivity, ctx: ActivityResolutionContext, weapon: Weapon | None
) -> list[DamagePartBlock]:
    """The damage parts a hit rolls: the stat block's implicit ``@mod``
    (``_implicit_mod_damage_parts``), then a summoner's flat damage bonus
    (``_with_attack_damage_bonus``). Every attack without a stat-block carrier
    rolls its parts as shipped."""
    magnitudes = ctx.stat_block_magnitudes
    return _with_attack_damage_bonus(
        _implicit_mod_damage_parts(activity, ctx, weapon),
        magnitudes.attack_damage_bonus if magnitudes is not None else 0,
    )


def _with_attack_damage_bonus(parts: list[DamagePartBlock], bonus: int) -> list[DamagePartBlock]:
    """``parts`` with ``bonus`` added to the first part's flat bonus. SRD 5.2
    Draconic Spirit, Rend: "Hit: 1d6 + 4 + the spell's level Piercing damage"
    (Foundry ``bonuses.attackDamage``). A flat bonus is never doubled on a
    Critical Hit: only dice are. ``parts`` itself for a zero bonus or no part."""
    if not bonus or not parts:
        return parts
    first = parts[0]
    text = f"{first.bonus} + {bonus}" if first.bonus else str(bonus)
    return [first.model_copy(update={"bonus": text}), *parts[1:]]


def _implicit_mod_damage_parts(
    activity: AttackActivity, ctx: ActivityResolutionContext, weapon: Weapon | None
) -> list[DamagePartBlock]:
    """The damage parts with a stat block's implicit ability modifier.

    Foundry adds the ability modifier to a weapon's base damage as it rolls it
    (``AttackActivityData._processDamagePart``: "Ensure `@mod` is present in
    damage unless it is positive and an off-hand attack or damage is a flat
    value"), and the dataset folds a stat-block attack's base damage into
    ``parts[0]`` without that ``@mod``. Under a stat-block carrier (C21: a
    transformed creature's form, a summon) the modifier comes back — for an
    ``include_base`` attack with no weapon, a first part that rolls dice, and
    no part already carrying ``@mod`` — so the Wolf's Bite is 1d6 + 2. Every
    other attack rolls its parts as shipped.
    """
    parts = list(activity.damage.parts)
    first = parts[0] if parts else None
    if (
        ctx.stat_block_magnitudes is None
        or ctx.base_spell_level is not None
        or activity.attack.type.classification == "spell"
        or weapon is not None
        or not activity.damage.include_base
        or first is None
        or not (first.number and first.denomination)
        or any("@mod" in part.bonus or "@mod" in part.custom.formula for part in parts)
    ):
        return parts
    bonus = f"{first.bonus} + @mod" if first.bonus else "@mod"
    return [first.model_copy(update={"bonus": bonus}), *parts[1:]]


def _damage_source_id(
    activity: AttackActivity, weapon: Weapon | None, override: str | None
) -> str | None:
    """C15 — damage-source attribution (``DamageApplied.source_id``): an
    explicit ``override`` (the Cleave chain's ``"mastery:cleave"``) wins;
    else base weapon damage attributes to the weapon's slug; a synthesized
    legacy-fixture swing (no weapon, see
    ``orchestrator._synthesize_attack_from_legacy_fields``) attributes to its
    synthesized activity id instead. A non-weapon, non-synthesized attack
    (e.g. a spell attack) yields ``None`` this cluster — cast attribution is a
    C17+ seam.
    """
    if override is not None:
        return override
    if weapon is not None:
        return weapon.slug
    if activity.id.startswith("synth:"):
        return activity.id
    return None


_SINGLE_DIE_RE = re.compile(r"^(\d*)d(\d+)$")


def _average_damage(dice: str) -> float | None:
    """Mean of a flat number or one ``NdM`` term; ``None`` for anything else."""
    if dice.isdigit():
        return float(dice)
    match = _SINGLE_DIE_RE.match(dice)
    if match is None:
        return None
    return int(match.group(1) or 1) * (int(match.group(2)) + 1) / 2


def _martial_arts_parts(parts: list[DamagePart], die: int | str | None) -> list[DamagePart]:
    """SRD 5.2 Martial Arts Die: "You can roll 1d6 in place of the normal damage
    of your Unarmed Strike or Monk weapons" — taken only when it beats the
    weapon's own damage on average (the Unarmed Strike's flat 1 always loses)."""
    if not parts or not isinstance(die, str):
        return parts
    martial_die = f"1{die}" if die.startswith("d") else die
    martial, own = _average_damage(martial_die), _average_damage(parts[0].dice)
    if martial is None or own is None or martial <= own:
        return parts
    return [parts[0].model_copy(update={"dice": martial_die}), *parts[1:]]


def _roll_base_weapon_damage(
    weapon: Weapon,
    ctx: ActivityResolutionContext,
    by_type: dict[str, int],
    governing_ability: str | None,
    *,
    is_crit: bool,
    die_floor: int | None = None,
) -> str | None:
    """Roll the weapon's base ``damage_parts`` into ``by_type``; return first type.

    Each part's bare ``.dice`` is rolled (crit-doubled). The governing ability mod
    and the weapon's ``magical_bonus`` are added once, to the FIRST part — Foundry
    folds ``@mod`` into the first weapon damage term, and a +N weapon adds N to
    damage (SRD §Magic Weapons). The weapon dice carry no mod, so adding here does
    not double-count.

    SRD 5.2 Versatile property — "The weapon deals that damage when used with
    two hands to make a melee attack." When ``ctx.use_versatile_damage`` is set
    (the orchestrator has already confirmed a two-handed grip + VERSATILE +
    melee swing) AND the weapon carries ``versatile_damage``, that single part
    is rolled INSTEAD OF ``damage_parts`` — crit doubling and the ability-mod
    fold apply identically to either die.

    ``die_floor`` (from ``_great_weapon_fighting_floor``) raises every rolled
    face on these dice to at least that value; ``None`` for every swing without
    the feat, keeping today's rolls byte-identical.

    SRD 5.2 Martial Arts — when it applies to this swing (``_martial_arts_
    applies``), the FIRST part's dice are swapped for the caster's Martial
    Arts die via ``_martial_arts_parts`` (only when that die rolls higher on
    average; the Unarmed Strike's flat 1 always loses to it).
    """
    first_type: str | None = None
    flat_addition = weapon.magical_bonus
    if governing_ability is not None:
        mod = ctx.ability_mod(governing_ability)
        # SRD 5.2 Light property: "you don't add your ability modifier to the
        # extra attack's damage unless that modifier is negative."
        if ctx.suppress_positive_ability_damage_mod and mod > 0:
            mod = 0
        flat_addition += mod

    parts = weapon.damage_parts
    if ctx.use_versatile_damage and weapon.versatile_damage is not None:
        parts = [weapon.versatile_damage]

    if _martial_arts_applies(ctx, weapon):
        parts = _martial_arts_parts(parts, ctx.scale_values.get("monk.die"))

    for index, part in enumerate(parts):
        rolled = roll_damage_part(part, ctx.rng, crit=is_crit, die_floor=die_floor)
        if index == 0:
            rolled += flat_addition
            first_type = part.damage_type
        by_type[part.damage_type] += rolled
    return first_type


def _part_type(
    part: DamagePartBlock, activity_id: str, ctx: ActivityResolutionContext
) -> str | None:
    """The single damage type an activity part applies as.

    Mirrors ``activities/damage.py:_part_type``: a single-type part applies as that
    type; a multi-type part resolves the player's ``ctx.damage_type_choices`` (or
    defaults to the first, logged at INFO); a typeless part is logged and skipped.
    """
    if not part.types:
        _LOGGER.warning(
            "damage_part_untyped activity_id=%s denomination=%s number=%s",
            activity_id,
            part.denomination,
            part.number,
        )
        return None
    if len(part.types) == 1:
        return part.types[0]

    chosen = ctx.damage_type_choices.get(activity_id)
    if chosen is not None and chosen in part.types:
        return chosen
    if chosen is not None:
        _LOGGER.warning(
            "damage_type_choice_invalid activity_id=%s chose=%s options=%s",
            activity_id,
            chosen,
            part.types,
        )
    _LOGGER.info(
        "damage_type_defaulted activity_id=%s chose=%s options=%s",
        activity_id,
        part.types[0],
        part.types,
    )
    return part.types[0]


def _resolve_critical_bonus(
    bonus: str, ctx: ActivityResolutionContext, governing_ability: str | None
) -> int:
    """Resolve @-tokens in ``damage.critical.bonus`` and fold it to an int.

    The crit bonus is a flat formula (the Mace of Smiting ships ``"7"``); it folds
    via the seeded rng for parity with the dice path even though the SRD corpus
    carries no dice in it.
    """
    resolved = resolve_roll_data(bonus, ctx, ability=governing_ability)
    return roll_expr(resolved, ctx.rng)
