"""F2 — the single SRD 5.2 D20 Test primitive (attack, save, check).

SRD 5.2 "Advantage and Disadvantage": when a roll is affected by any number
of advantage sources and any number of disadvantage sources at once, they
cancel out — the roll is made normally, regardless of how many of each kind
apply. Multiple sources of the *same* kind never stack.

Foundry parity: ``module/dice/d20-roll.mjs`` (``advantageMode`` selects
``kh``/``kl`` on a 2d20 formula rather than branching on separate rolls).

Purity boundary (CLAUDE.md): this module imports nothing from
``orchestrator`` — it is a pure function of an RNG, a modifier, and a typed
set of advantage/disadvantage sources.

Draw discipline: normal mode consumes exactly one ``rng.randint(1, 20)``
call so pre-F2 seeded combat scenarios stay byte-identical; only
advantage/disadvantage mode consumes two. ``forced_natural`` (fumble/crit
test scaffolding, future rules hooks) consumes zero draws.
"""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass
from fractions import Fraction

from dnd5e_engine.activities.arithmetic import Expression, parse_expression
from dnd5e_engine.events import AdvantageMode, AdvantageSource


@dataclass(frozen=True)
class AdvantageSources:
    """Retain ordered typed causes for one D20 Test; only presence affects its mode."""

    advantage: tuple[AdvantageSource, ...] = ()
    disadvantage: tuple[AdvantageSource, ...] = ()


@dataclass(frozen=True)
class D20Result:
    """The outcome of a single SRD 5.2 D20 Test.

    ``first`` is the FIRST d20 drawn (the only one in ``normal`` mode);
    ``kept`` is the face actually used for the total once
    advantage/disadvantage resolution has picked higher/lower. The two are
    equal in ``normal`` mode and whenever ``forced_natural`` is supplied.

    The field is deliberately NOT called ``natural``: ``AttackRolled.natural``
    is the KEPT die (the die the natural-20 crit / natural-1 fumble test
    reads), and two same-named fields meaning different things is a footgun.
    ``faces`` records both draws in order for advantage/disadvantage; ties
    retain the first face. A forced natural records its supplied face although
    it consumes no RNG. Directional source lists retain exact causes; the
    flattened ``sources`` tuple keeps historical event labels.
    """

    first: int
    kept: int
    modifier: int
    total: int
    mode: AdvantageMode
    sources: tuple[AdvantageSource, ...]
    faces: tuple[int, ...] = ()
    kept_index: int = 0
    forced: bool = False
    advantage_sources: tuple[AdvantageSource, ...] = ()
    disadvantage_sources: tuple[AdvantageSource, ...] = ()


@dataclass(frozen=True)
class ExtraDieGroup:
    """One pre-roll signed dice source; each face is drawn in group order."""

    count: int
    sides: int
    sign: int
    source: str

    def __post_init__(self) -> None:
        """Reject malformed dice before any candidate RNG draw."""
        if (
            type(self.count) is not int
            or self.count < 1
            or type(self.sides) is not int
            or self.sides < 2
            or type(self.sign) is not int
            or self.sign not in (-1, 1)
            or not isinstance(self.source, str)
            or not self.source
        ):
            raise ValueError("invalid signed extra die group")


@dataclass(frozen=True)
class ExtraDieRoll:
    """Ordered raw faces for one signed source, before applying its sign."""

    group: ExtraDieGroup
    faces: tuple[int, ...]

    @property
    def total(self) -> int:
        """Signed contribution to the attack total."""
        return self.group.sign * sum(self.faces)


@dataclass(frozen=True)
class AttackDiceResult:
    """One d20 test and all extra dice drawn from the same candidate RNG."""

    d20: D20Result
    extra_rolls: tuple[ExtraDieRoll, ...]
    total: int


@dataclass(frozen=True)
class HitOutcome:
    """Initial attack outcome and the rule that decided it."""

    is_crit: bool
    is_hit: bool
    reason: str


def attack_dice_fact_check(
    sources: AdvantageSources | None,
    extra_dice: tuple[ExtraDieGroup, ...] | None,
) -> tuple[str, ...]:
    """Report only missing dice-mode and extra-dice facts; reject malformed facts."""
    missing: list[str] = []
    if sources is None:
        missing.append("advantage_sources")
    elif not isinstance(sources, AdvantageSources):
        raise ValueError("invalid attack advantage sources")
    if extra_dice is None:
        missing.append("extra_dice")
    elif any(not isinstance(group, ExtraDieGroup) for group in extra_dice):
        raise ValueError("invalid signed extra die group")
    return tuple(missing)


def attack_hit_fact_check(
    modifier: int | None, ac: int | None, critical_threshold: int | None
) -> tuple[str, ...]:
    """Report missing fixed-hit facts independently of dice preparation."""
    missing: list[str] = []
    if modifier is None:
        missing.append("attack_modifier")
    elif type(modifier) is not int:
        raise ValueError("invalid attack_modifier")
    missing.extend(attack_hit_static_fact_check(ac, critical_threshold))
    return tuple(missing)


def attack_hit_static_fact_check(ac: int | None, critical_threshold: int | None) -> tuple[str, ...]:
    """Validate known hit dependencies before a bound bonus formula can draw."""
    missing: list[str] = []
    if ac is None:
        missing.append("effective_ac")
    elif type(ac) is not int:
        raise ValueError("invalid effective_ac")
    if critical_threshold is None:
        missing.append("critical_threshold")
    elif type(critical_threshold) is not int or not 1 <= critical_threshold <= 20:
        raise ValueError("critical threshold must be in 1..20")
    return tuple(missing)


def parse_signed_extra_dice(expression: str, source: str) -> tuple[int, tuple[ExtraDieGroup, ...]]:
    """Normalize an additive signed dice expression without drawing RNG.

    Return its fixed contribution and ordered groups. Multiplication, min/max,
    and other supported general arithmetic are intentionally outside this
    attack-specific representation and raise ValueError.
    """
    if not source:
        raise ValueError("extra die source is required")
    fixed = 0
    groups: list[ExtraDieGroup] = []

    def visit(node: Expression, sign: int) -> None:
        """Flatten additive AST nodes while retaining the original die order."""
        nonlocal fixed
        if node.op in ("+", "-"):
            visit(node.args[0], sign)
            visit(node.args[1], sign if node.op == "+" else -sign)
        elif node.op in ("unary+", "unary-"):
            visit(node.args[0], sign if node.op == "unary+" else -sign)
        elif node.op == "int":
            fixed += sign * node.value
        elif node.op == "dice":
            count = node.args[0].value
            if count:
                groups.append(ExtraDieGroup(count, node.value, sign, source))
        else:
            raise ValueError("attack extra dice require an additive expression")

    visit(parse_expression(expression), 1)
    return fixed, tuple(groups)


def roll_attack_dice(
    rng: random.Random,
    modifier: int,
    sources: AdvantageSources,
    *,
    extra_dice: tuple[ExtraDieGroup, ...] = (),
    forced_natural: int | None = None,
) -> AttackDiceResult:
    """Draw d20 then ordered extra dice, retaining each source and raw face.

    A forced natural is the existing test seam and consumes no d20 draw; extra
    dice still draw normally. The caller owns RNG capture and publication.
    """
    groups = tuple(extra_dice)
    if any(not isinstance(group, ExtraDieGroup) for group in groups):
        raise ValueError("invalid signed extra die group")
    d20 = roll_d20_test(rng, modifier, sources, forced_natural=forced_natural)
    rolls = tuple(
        ExtraDieRoll(group, tuple(rng.randint(1, group.sides) for _ in range(group.count)))
        for group in groups
    )
    return AttackDiceResult(d20, rolls, d20.total + sum(roll.total for roll in rolls))


def resolve_attack_hit(
    natural: int | None,
    total: int | None,
    ac: int | None,
    *,
    critical_threshold: int = 20,
    auto_crit_on_hit: bool = False,
    empty_position: bool = False,
) -> HitOutcome:
    """Resolve the initial hit, including an admitted empty position without dice.

    An empty position is already known to be legal and unoccupied by target
    admission. It needs no d20, modifier, AC or critical facts. The caller
    retains its candidate RNG unchanged and owns payment and event adoption.
    """
    if empty_position:
        if natural is not None or total is not None or ac is not None:
            raise ValueError("empty position cannot carry attack dice or AC")
        return HitOutcome(False, False, "empty_position")
    if type(natural) is not int or not 1 <= natural <= 20:
        raise ValueError("natural d20 face must be in 1..20")
    if type(total) is not int or type(ac) is not int:
        raise ValueError("attack total and AC must be known integers")
    if type(critical_threshold) is not int or not 1 <= critical_threshold <= 20:
        raise ValueError("critical threshold must be in 1..20")
    if natural == 1:
        return HitOutcome(False, False, "natural_1")
    if natural >= critical_threshold:
        return HitOutcome(True, True, "critical_threshold")
    if total < ac:
        return HitOutcome(False, False, "below_ac")
    return HitOutcome(auto_crit_on_hit, True, "hit_auto_crit" if auto_crit_on_hit else "ac")


def exact_attack_odds(
    modifier: int,
    ac: int,
    sources: AdvantageSources,
    *,
    extra_dice: tuple[ExtraDieGroup, ...] = (),
    critical_threshold: int = 20,
    auto_crit_on_hit: bool = False,
) -> Fraction:
    """Return exact hit probability using the same initial hit predicate.

    Convolve independent extra dice by signed sum, then weight normal or
    two-d20 kept faces. No RNG is consumed. Crits count as hits.
    """
    groups = tuple(extra_dice)
    if any(not isinstance(group, ExtraDieGroup) for group in groups):
        raise ValueError("invalid signed extra die group")
    # Validate the hit facts even if a particular distribution cannot reach them.
    resolve_attack_hit(1, 1 + modifier, ac, critical_threshold=critical_threshold)
    distribution: Counter[int] = Counter({0: 1})
    denominator = 1
    for group in groups:
        for _ in range(group.count):
            distribution = _convolve_die(distribution, group)
            denominator *= group.sides
    mode = resolve_mode(sources)
    faces = (
        (face, 1 if mode == "normal" else (2 * face - 1 if mode == "advantage" else 41 - 2 * face))
        for face in range(1, 21)
    )
    d20_denominator = 20 if mode == "normal" else 400
    hits = sum(
        weight * count
        for natural, weight in faces
        for extra, count in distribution.items()
        if resolve_attack_hit(
            natural,
            natural + modifier + extra,
            ac,
            critical_threshold=critical_threshold,
            auto_crit_on_hit=auto_crit_on_hit,
        ).is_hit
    )
    return Fraction(hits, d20_denominator * denominator)


def _convolve_die(distribution: Counter[int], group: ExtraDieGroup) -> Counter[int]:
    """Add one die to an exact signed-sum distribution."""
    result: Counter[int] = Counter()
    for total, count in distribution.items():
        for face in range(1, group.sides + 1):
            result[total + group.sign * face] += count
    return result


def legacy_sources(sources: AdvantageSources) -> tuple[AdvantageSource, ...]:
    """Keep flattened event tokens stable while directional evidence names each rule."""

    def collapse(values: tuple[AdvantageSource, ...]) -> tuple[AdvantageSource, ...]:
        """Fold condition and Heavy detail without dropping unrelated repeats."""
        result: list[AdvantageSource] = []
        seen_condition_sides: set[AdvantageSource] = set()
        for value in values:
            if value.startswith("attacker:") or value.startswith("target:"):
                coarse: AdvantageSource = (
                    "condition:attacker" if value.startswith("attacker:") else "condition:target"
                )
                if coarse in seen_condition_sides:
                    continue
                seen_condition_sides.add(coarse)
                result.append(coarse)
            else:
                if value in ("condition:attacker", "condition:target"):
                    seen_condition_sides.add(value)
                if value == "weapon:Heavy":
                    # Heavy and another trait shared one attack token before
                    # directional evidence distinguished the weapon property.
                    if "trait" not in values:
                        result.append("trait")
                elif value in (
                    "flag:AttackerAttack",
                    "flag:AttackerStrengthAttack",
                    "flag:TargetAttackAgainst",
                    "flag:AttackerDisadvantage",
                ):
                    if "flag" not in result:
                        result.append("flag")
                else:
                    if value in (
                        "trait:MagicResistance",
                        "trait:Vex",
                        "trait:Sap",
                        "trait:PackTactics",
                        "trait:SunlightSensitivity",
                    ):
                        if "trait" not in result:
                            result.append("trait")
                    else:
                        result.append(value)
        return tuple(result)

    return collapse(sources.advantage) + collapse(sources.disadvantage)


def resolve_mode(s: AdvantageSources) -> AdvantageMode:
    """SRD 5.2 "Advantage and Disadvantage": any advantage + any
    disadvantage cancel to normal, regardless of how many of each apply."""
    if s.advantage and s.disadvantage:
        return "normal"
    if s.advantage:
        return "advantage"
    if s.disadvantage:
        return "disadvantage"
    return "normal"


def roll_d20_test(
    rng: random.Random,
    modifier: int,
    sources: AdvantageSources,
    *,
    forced_natural: int | None = None,
) -> D20Result:
    """Resolve one SRD 5.2 D20 Test.

    Normal mode draws exactly one d20; advantage/disadvantage draws
    exactly two and keeps the higher/lower. ``forced_natural`` bypasses
    the RNG entirely (zero draws) and is used by callers that need to
    pin the natural roll (e.g. deterministic crit/fumble scaffolding).
    """
    mode = resolve_mode(sources)
    applied = legacy_sources(sources)
    faces: tuple[int, ...]
    if forced_natural is not None:
        kept = first = int(forced_natural)
        faces = (first,)
    elif mode == "normal":
        kept = first = rng.randint(1, 20)
        faces = (first,)
    else:
        first, second = rng.randint(1, 20), rng.randint(1, 20)
        kept = max(first, second) if mode == "advantage" else min(first, second)
        faces = (first, second)
    kept_index = faces.index(kept)
    return D20Result(
        first,
        kept,
        modifier,
        kept + modifier,
        mode,
        applied,
        faces,
        kept_index,
        forced_natural is not None,
        sources.advantage,
        sources.disadvantage,
    )
