"""The single saving-throw primitive shared by the ``save`` kind and weapon mastery.

A saving throw is one concept: short-circuit to failure if the target auto-fails
this ability (``ctx.passive_save_auto_fail`` — no d20 drawn), else roll a natural
d20 (honoring the ``force_save_d20`` test seam for the first target only, plus
target-side advantage/disadvantage from ``ctx.passive_save_adv`` /
``passive_save_dis``), add the target's RESOLVED per-ability save modifier off
``ctx.passive_save_modifiers`` and the rolled ``ctx.passive_save_bonus`` dice
(Bless/Bane), and compare ``total >= dc``. Both ``activities/save.py`` (per-target
loop) and ``activities/mastery.py`` (a single topple Con save) used to
re-implement this independently; this module owns it once.

The caller still constructs and emits ``SaveRolled`` because the two sites carry
different surrounding context — ``save.py`` emits per target inside its loop with
the activity's save ability, while ``mastery.py`` emits a single ``con`` save
before applying ``prone``. The shared piece is the ROLL + MODIFIER + COMPARISON,
not the event shape, so the primitive returns a ``SaveRoll`` envelope (total,
success, kept natural, flat modifier, advantage sources) and the caller decides
what event to emit.

MIRRORS, does not import from, ``effects/save.py``:

* the natural d20 honors ``ctx.variables["force_save_d20"]`` for the FIRST target
  (``target_index == 0``) only — every other target rolls live off ``ctx.rng`` so
  a forced value never silently reuses one kept d20 across a multi-target save.
* the target modifier is the RESOLVED per-ability integer off the per-target
  sidecar (``ctx.passive_save_modifiers[entity_id][ability]``), NOT rebuilt from
  ability score + proficiency; an absent target / ability contributes +0.
* auto-fail / advantage / disadvantage / save-bonus are sourced from the same
  per-target sidecar shape the OLD the legacy evaluator path read off the host effect store; empty
  sidecars reproduce the prior single-d20 + per-ability-mod behavior exactly.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final, Literal

import d20
from dnd5e_srd_data.schema.monster import MonsterTraitMechanic

from dnd5e_engine.activities.d20 import AdvantageSources, D20Result, legacy_sources, roll_d20_test
from dnd5e_engine.events import (
    AdvantageMode,
    AdvantageSource,
    RollD20Detail,
    RollDetail,
    RollDieModifier,
    RollFixedModifier,
)
from dnd5e_engine.rules.conditions import project_passive_save_modifiers
from dnd5e_engine.spatial import cover_bonus

if TYPE_CHECKING:
    from dnd5e_engine.types.combat import Combatant

    from .context import ActivityResolutionContext

# Test-determinism seam for the natural save d20 (our own code; effects/save.py
# has none and relies on a seeded ctx.rng). Scoped to the first target.
FORCE_SAVE_D20: Final = "force_save_d20"
_CONDITION_SAVE_DISADVANTAGE_REASONS: dict[str, AdvantageSource] = {
    "restrained": "target:Restrained",
}


@dataclass(frozen=True)
class SaveBonusDie:
    """One admitted signed die carrying its fixed source identity."""

    source: str
    sides: int
    sign: Literal[-1, 1]


@dataclass(frozen=True)
class SaveRoll:
    """The resolved outcome of one saving throw, with its D20 Test provenance.

    A named envelope rather than a bare tuple (CLAUDE.md: results are named
    envelopes) because the callers now forward the roll breakdown onto
    ``SaveRolled``.

    * ``natural`` is the KEPT die (post advantage/disadvantage), or ``None``
      for an automatic outcome where no die was drawn.
    * ``modifier`` is the FLAT, deterministic part of the total — the resolved
      per-ability save modifier plus any Dexterity cover bonus. It EXCLUDES the
      ``passive_save_bonus`` dice (SRD §Bless / §Bane), which must be rolled
      AFTER the d20 to keep the seeded draw ORDER intact; mirrors the
      ``AttackRolled.modifier`` convention. So ``total == natural + modifier``
      holds only when no Bless/Bane-style sidecar is active on the target.
    * ``mode`` is the resolved SRD 5.2 D20 Test mode (advantage and
      disadvantage cancel to ``"normal"``); an automatic save reports
      ``"normal"`` since no die was rolled.
    * ``sources`` retains historical flattened labels; the directional lists
      preserve each applicable typed cause even when modes cancel.
    * ``roll_detail`` records the d20 faces and signed contributions for
      callers that emit structured evidence; automatic results have no d20.
    """

    total: int
    succeeded: bool
    natural: int | None
    modifier: int
    mode: AdvantageMode
    sources: tuple[AdvantageSource, ...]
    roll_detail: RollDetail | None = None
    advantage_sources: tuple[AdvantageSource, ...] = ()
    disadvantage_sources: tuple[AdvantageSource, ...] = ()
    # C18 §Monster action economy — SRD 5.2 Legendary Resistance. Set to the
    # saving entity's REMAINING pool (post-decrement) iff this save FAILED but
    # was converted to a success by a pre-armed Legendary Resistance use;
    # ``None`` otherwise (not armed, or the save succeeded on its own — SRD:
    # "If the monster fails a saving throw" only). The caller emits
    # ``SaveRolled`` (already carrying the converted ``succeeded=True``) and
    # THEN, when this is not ``None``, ``LegendaryResistanceUsed`` — so a host
    # always sees the roll before the narration of the resistance spend.
    legendary_resistance_remaining: int | None = None


def roll_save(
    ctx: ActivityResolutionContext,
    target: Combatant,
    ability: str,
    dc: int,
    *,
    target_index: int = 0,
    ignore_cover: bool = False,
    additional_sources: AdvantageSources | None = None,
    fixed_contributions: tuple[RollFixedModifier, ...] | None = None,
    bonus_dice: tuple[SaveBonusDie, ...] = (),
) -> SaveRoll:
    """Roll ``target``'s ``ability`` save vs ``dc``; return the ``SaveRoll`` envelope.

    Mirrors the full target-side save sidecar the OLD the legacy evaluator path
    (``effects/save.py``) consumed:

    * ``ctx.target_auto_success_ids`` — a canonical activity's type predicate
      makes these selected creatures automatically succeed, without d20 or
      bonus dice. The outcome takes precedence over condition auto-failure.
    * ``ctx.passive_save_auto_fail[id]`` — if ``ability`` (upper-case) is listed
      (Paralyzed / Stunned / Petrified / Unconscious auto-fail STR + DEX), the
      save short-circuits to a failed ``SaveRoll`` with NO d20 draw, so the
      deterministic rng stream is not perturbed (matches ``conditions.py`` +
      ``effects/save.py:_is_auto_fail``).
    * ``ctx.passive_save_adv[id]`` / ``ctx.passive_save_dis[id]`` — advantage /
      disadvantage on the d20, fed to the shared ``roll_d20_test`` primitive
      (F2c); an ability present in both cancels to normal (SRD 5.2 §Advantage
      and Disadvantage, the legacy evaluator ``reconcile_adv``).
    * ``ctx.passive_save_modifiers[id][ability]`` — the resolved per-ability
      integer modifier (absent → +0).
    * ``ctx.d20_test_penalty[id]`` — SRD 5.2 Exhaustion's flat ``-2 x level``
      on every D20 Test, folded into the modifier (absent → +0; a flat
      modifier draws no dice, so an unexhausted stream is unmoved).
    * ``ctx.passive_save_bonus[id]`` — a signed dice-expression string (Bless
      ``"+1d4"`` / Bane ``"-1d4"``), rolled through ``ctx.rng`` (absent → +0).
    * ``ctx.target_cover[id]`` — SRD 5.2 §Cover: half (+2) / three-quarters
      (+5) cover adds directly to a **Dexterity** save's total (a bonus to
      the covered creature's OWN roll, not a DC adjustment — "a bonus to AC
      AND Dexterity saving throws"). Inert for any other ability.
    * ``ignore_cover`` — SRD 5.2 Sacred Flame: the Half/Three-Quarters bonus is
      skipped (data field ``SaveBlock.ignore_cover``, C22).

    The natural d20 honors ``ctx.variables["force_save_d20"]`` for the first
    target (``target_index == 0``) only. Success is ``total >= dc``, subject to
    the C18 Legendary Resistance conversion below. The caller emits
    ``SaveRolled`` (the event field set differs per call site). Empty
    sidecars reproduce the prior single-d20 + per-ability-mod behavior exactly.
    ``fixed_contributions`` lets an admitted caller expose the components of
    its resolved base modifier; other callers retain its aggregate provenance.
    ``bonus_dice`` supplies typed dice with their application identities.
    They are rolled in supplied order after the d20 and never on automatic results.
    """
    # An automatic outcome is still a saving throw. Consume the one-use clause
    # once, even though no d20 is drawn and no advantage mode applies.
    next_disadvantage = (
        ctx.consume_next_save_modifier(target.entity_id)
        if ctx.consume_next_save_modifier is not None
        else False
    )
    if target.entity_id in ctx.target_auto_success_ids:
        return SaveRoll(
            total=dc,
            succeeded=True,
            natural=None,
            modifier=0,
            mode="normal",
            sources=(),
            roll_detail=RollDetail(status="automatic_success", d20=None),
        )
    if _is_auto_fail(ctx, target, ability):
        return _convert_if_legendary_resistance_armed(
            ctx,
            target,
            SaveRoll(
                total=0,
                succeeded=False,
                natural=None,
                modifier=0,
                mode="normal",
                sources=(),
                roll_detail=RollDetail(status="automatic_failure", d20=None),
            ),
        )
    modifier = _target_save_modifier(ctx, target, ability)
    contributions: list[RollFixedModifier | RollDieModifier] = list(
        fixed_contributions
        if fixed_contributions is not None
        else (RollFixedModifier(source="resolved_save_modifier", value=modifier),)
    )
    # SRD 5.2 Exhaustion — flat ``-2 x level`` on every D20 Test.
    penalty = ctx.d20_test_penalty.get(target.entity_id, 0)
    modifier += penalty
    if penalty:
        contributions.append(RollFixedModifier(source="exhaustion", value=penalty))
    if ability == "dex" and not ignore_cover:
        cover = cover_bonus(ctx.target_cover.get(target.entity_id, "none"))
        modifier += cover
        if cover:
            contributions.append(RollFixedModifier(source="cover", value=cover))
    # Draw ORDER matters for determinism: the d20 first, the Bless/Bane bonus
    # dice after (folding those dice into the primitive's flat modifier would
    # mean rolling them BEFORE the d20 and would shift the seeded stream).
    roll = _roll_save_d20(
        ctx,
        target,
        ability,
        modifier,
        target_index=target_index,
        next_disadvantage=next_disadvantage,
        additional_sources=additional_sources,
    )
    bonus = _passive_save_bonus(ctx, target, contributions)
    for die in bonus_dice:
        face = ctx.rng.randint(1, die.sides)
        value = die.sign * face
        contributions.append(
            RollDieModifier(source=die.source, sides=die.sides, face=face, value=value)
        )
        bonus += value
    total = roll.total + bonus
    return _convert_if_legendary_resistance_armed(
        ctx,
        target,
        SaveRoll(
            total=total,
            succeeded=total >= dc,
            natural=roll.kept,
            modifier=roll.modifier,
            mode=roll.mode,
            sources=roll.sources,
            advantage_sources=roll.advantage_sources,
            disadvantage_sources=roll.disadvantage_sources,
            roll_detail=RollDetail(
                status="rolled",
                d20=RollD20Detail(
                    faces=list(roll.faces),
                    kept_index=roll.kept_index,
                    origin="forced" if roll.forced else "rng",
                ),
                modifiers=contributions,
            ),
        ),
    )


def _convert_if_legendary_resistance_armed(
    ctx: ActivityResolutionContext, target: Combatant, roll: SaveRoll
) -> SaveRoll:
    """SRD 5.2 Legendary Resistance — "If the monster fails a saving throw,
    it can choose to succeed instead."

    A no-op unless ``roll.succeeded`` is ``False`` AND the target has an
    armed use pending (``ctx.legendary_resistance_armed``) AND at least one
    use remains (``ctx.legendary_resistances_remaining_by_entity``) — a
    successful save never spends a use (the SRD sentence only triggers on a
    FAILURE), and an armed-but-exhausted pool (a resolution that already
    burned every remaining use earlier in the same hydration payload's
    lifetime) converts nothing further. Both sidecar dicts are decremented in
    lockstep here; the orchestrator reconciles the authoritative ``Combatant``
    pool afterward via ``_sync_legendary_resistance`` (the "read the events"
    pattern the reaction drains already use). Draws no dice.
    """
    if roll.succeeded:
        return roll
    entity_id = target.entity_id
    armed = ctx.legendary_resistance_armed.get(entity_id, 0)
    remaining = ctx.legendary_resistances_remaining_by_entity.get(entity_id, 0)
    if armed <= 0 or remaining <= 0:
        return roll
    ctx.legendary_resistance_armed[entity_id] = armed - 1
    new_remaining = remaining - 1
    ctx.legendary_resistances_remaining_by_entity[entity_id] = new_remaining
    return SaveRoll(
        total=roll.total,
        succeeded=True,
        natural=roll.natural,
        modifier=roll.modifier,
        mode=roll.mode,
        sources=roll.sources,
        roll_detail=roll.roll_detail,
        advantage_sources=roll.advantage_sources,
        disadvantage_sources=roll.disadvantage_sources,
        legendary_resistance_remaining=new_remaining,
    )


def _is_auto_fail(ctx: ActivityResolutionContext, target: Combatant, ability: str) -> bool:
    """True when ``target`` auto-fails the ``ability`` save (no d20).

    SRD §Conditions: Paralyzed / Stunned / Petrified / Unconscious creatures
    auto-fail STR + DEX saves. The sidecar lists ability codes UPPER-case
    (``conditions.py``); normalize the activity's lower-case ability to match.
    """
    auto_fail = ctx.passive_save_auto_fail.get(target.entity_id, [])
    return ability.upper() in auto_fail


def _roll_save_d20(
    ctx: ActivityResolutionContext,
    target: Combatant,
    ability: str,
    modifier: int,
    *,
    target_index: int,
    next_disadvantage: bool = False,
    additional_sources: AdvantageSources | None = None,
) -> D20Result:
    """The save's D20 Test, honoring ``variables["force_save_d20"]`` + adv/dis.

    Delegates to the shared ``activities/d20.py::roll_d20_test`` primitive (F2c)
    so every d20 in the engine resolves advantage in ONE place. ``modifier`` is
    the flat, deterministic part of the save total (see ``SaveRoll.modifier``).

    Draw discipline is unchanged by the delegation: normal mode consumes exactly
    one ``rng.randint(1, 20)``, advantage/disadvantage exactly two, a forced
    value zero.

    The forced value is a TEST seam scoped to the FIRST target only
    (``target_index == 0``), mirroring ``activities/attack.py``'s ``force_d20``
    discipline: every other target rolls live off ``ctx.rng`` so a forced value
    never silently reuses one kept d20 across a multi-target save. A forced value
    bypasses adv/dis (the test pins the kept natural directly).

    Advantage / disadvantage are sourced from ``ctx.passive_save_adv`` /
    ``ctx.passive_save_dis`` (UPPER-case ability codes); an ability present in
    both cancels to normal (SRD 5.2 §Advantage and Disadvantage — the primitive
    owns that reconciliation now). Condition projection supplies these sidecars;
    the distinct Dodge benefit comes from ``ctx.dodge_save_advantage`` on DEX saves.
    Magic Resistance has a separate trait label. Flattened evidence remains
    readable for older receipts.
    """
    forced = ctx.variables.get(FORCE_SAVE_D20)
    forced_natural = int(forced) if forced is not None and target_index == 0 else None

    ability_upper = ability.upper()
    has_adv = ability_upper in ctx.passive_save_adv.get(target.entity_id, [])
    has_dis = ability_upper in ctx.passive_save_dis.get(target.entity_id, [])
    # SRD 5.2 stat-block trait "Magic Resistance": "has Advantage on saving
    # throws against spells and other magical effects". ``base_spell_level``
    # is set by every spell-cast path (cantrips included, level 0) and is
    # ``None`` for weapon attacks and features. Explicit magical provenance
    # additionally supports captured repeat saves and other magical effects;
    # a feature's SaveActivity kind alone is never evidence of magic.
    advantage: tuple[AdvantageSource, ...] = ("condition:target",) if has_adv else ()
    if ability_upper == "DEX" and ctx.dodge_save_advantage.get(target.entity_id):
        advantage = (*advantage, "dodge")
    if (
        ctx.base_spell_level is not None or ctx.save_is_magical
    ) and MonsterTraitMechanic.MAGIC_RESISTANCE in target.trait_mechanics:
        advantage = (*advantage, "trait:MagicResistance")
    disadvantage: tuple[AdvantageSource, ...] = ()
    if has_dis:
        condition_disadvantage = tuple(
            _CONDITION_SAVE_DISADVANTAGE_REASONS.get(name, "condition:target")
            for name in dict.fromkeys(
                condition.condition.lower() for condition in target.conditions
            )
            if ability_upper in project_passive_save_modifiers([name])["passive_save_dis"]
        )
        disadvantage = condition_disadvantage or ("condition:target",)
    if next_disadvantage:
        disadvantage = (*disadvantage, "effect")
    if additional_sources is not None:
        advantage = (*advantage, *additional_sources.advantage)
        disadvantage = (*disadvantage, *additional_sources.disadvantage)
    sources = AdvantageSources(advantage=advantage, disadvantage=disadvantage)
    roll = roll_d20_test(ctx.rng, modifier, sources, forced_natural=forced_natural)
    if "dodge" not in sources.advantage:
        return roll
    # Dodge's save contribution formerly occupied the condition sidecar.
    # Keep that coarse event token while directional evidence says Dodge;
    # attack-roll Dodge still keeps its own historical token.
    legacy_advantage: list[AdvantageSource] = []
    for source in sources.advantage:
        if source == "dodge":
            if "condition:target" not in legacy_advantage:
                legacy_advantage.append("condition:target")
        else:
            legacy_advantage.append(source)
    return replace(
        roll,
        sources=legacy_sources(AdvantageSources(tuple(legacy_advantage), sources.disadvantage)),
    )


def _passive_save_bonus(
    ctx: ActivityResolutionContext,
    target: Combatant,
    contributions: list[RollFixedModifier | RollDieModifier] | None = None,
) -> int:
    """Roll ``target``'s ``passive_save_bonus`` dice expression (Bless/Bane).

    Mirrors ``effects/save.py:_roll_passive_save_bonus``: the sidecar carries a
    signed dice-expression string (``"+1d4"`` Bless, ``"-1d4"`` Bane; stacked
    sources pre-joined as ``"a + b"``). Evaluated through ``ctx.rng`` so the
    bonus dice land in the same seed stream as the save d20. Absent / empty → +0.
    Optional contributions receive signed faces from the original AST walk.
    """
    expr = ctx.passive_save_bonus.get(target.entity_id)
    if not expr:
        return 0
    try:
        ast = d20.parse(expr)
    except d20.RollError as exc:
        raise ValueError(
            f"Unparseable passive_save_bonus dice expression {expr!r}; the "
            "orchestrator hydration must emit a d20-parseable signed expression "
            "(e.g. '-1d4' for Bane, '+1d4' for Bless)."
        ) from exc
    return _eval_node(ast.roll, ctx, contributions, source="passive_save_bonus")


def _eval_node(
    node: d20.ast.Node,
    ctx: ActivityResolutionContext,
    contributions: list[RollFixedModifier | RollDieModifier] | None = None,
    *,
    source: str = "passive_save_bonus",
    sign: int = 1,
) -> int:
    """Evaluate a parsed ``d20`` AST against ``ctx.rng`` (deterministic seed).

    Mirrors ``effects/save.py:_eval_node`` — ``d20.roll`` uses the global RNG;
    walking the AST and drawing each die face via ``ctx.rng`` keeps the bonus in
    the seeded stream. Supports the literal / dice / unary / binary / parenthetical
    node set the signed bonus expressions exercise. The optional contribution
    list records the same walk with the current unary/binary sign.
    """
    if isinstance(node, d20.ast.Literal):
        value = sign * int(node.value)
        if contributions is not None and value:
            contributions.append(RollFixedModifier(source=source, value=value))
        return value
    if isinstance(node, d20.ast.Dice):
        total = 0
        for _ in range(int(node.num)):
            face = ctx.rng.randint(1, int(node.size))
            total += sign * face
            if contributions is not None:
                contributions.append(
                    RollDieModifier(
                        source=source, sides=int(node.size), face=face, value=sign * face
                    )
                )
        return total
    if isinstance(node, d20.ast.UnOp):
        if node.op == "+":
            return _eval_node(node.value, ctx, contributions, source=source, sign=sign)
        if node.op == "-":
            return _eval_node(node.value, ctx, contributions, source=source, sign=-sign)
        raise ValueError(f"Unsupported unary op in passive_save_bonus: {node.op!r}")
    if isinstance(node, d20.ast.BinOp):
        left = _eval_node(node.left, ctx, contributions, source=source, sign=sign)
        if node.op == "+":
            return left + _eval_node(node.right, ctx, contributions, source=source, sign=sign)
        if node.op == "-":
            return left + _eval_node(node.right, ctx, contributions, source=source, sign=-sign)
        raise ValueError(f"Unsupported binary op in passive_save_bonus: {node.op!r}")
    if isinstance(node, d20.ast.Parenthetical):
        return _eval_node(node.value, ctx, contributions, source=source, sign=sign)
    raise ValueError(f"Unsupported node in passive_save_bonus: {type(node).__name__}")


def _target_save_modifier(ctx: ActivityResolutionContext, target: Combatant, ability: str) -> int:
    """The target's resolved save modifier for ``ability``.

    Mirrors ``effects/save.py:_read_save_modifier`` — read the RESOLVED per-
    ability integer off the per-target sidecar, never rebuilt from ability score
    + proficiency. ``Combatant`` carries no per-ability save table, so the value
    comes from ``ctx.passive_save_modifiers[entity_id][ability]``; an absent
    target or ability contributes +0 (the same 0 fallback the effects path uses).
    """
    return ctx.passive_save_modifiers.get(target.entity_id, {}).get(ability, 0)
