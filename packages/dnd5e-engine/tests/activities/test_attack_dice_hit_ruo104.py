"""RUO-104 exact attack dice, provenance, hit order and read-only odds."""

import random
from fractions import Fraction

import pytest
from dnd5e_srd_data.loader import BundledAssetLoader

from dnd5e_engine.activities.attack import _roll_attack_bonus, sourced_attack_bonus_terms
from dnd5e_engine.activities.context import ActivityResolutionContext
from dnd5e_engine.activities.d20 import (
    AdvantageSources,
    ExtraDieGroup,
    attack_dice_fact_check,
    attack_hit_fact_check,
    exact_attack_odds,
    parse_signed_extra_dice,
    resolve_attack_hit,
    roll_attack_dice,
)
from dnd5e_engine.activities.resolver import resolve_activity
from dnd5e_engine.events import AttackRolled, RollDieModifier
from dnd5e_engine.orchestrator import _fold_active_effect_changes
from dnd5e_engine.types.combat import Combatant
from dnd5e_engine.types.effects import ActiveEffect, ActiveEffectChange


@pytest.mark.parametrize(
    ("expression", "fixed", "groups"),
    [
        ("1d4", 0, ((1, 4, 1),)),
        ("2d4 - 1d6 + 3", 3, ((2, 4, 1), (1, 6, -1))),
        ("-d4 + d4 - 2", -2, ((1, 4, -1), (1, 4, 1))),
    ],
)
def test_signed_dice_normalization(expression, fixed, groups):
    actual_fixed, actual_groups = parse_signed_extra_dice(expression, "effect:one")
    assert actual_fixed == fixed
    assert tuple((g.count, g.sides, g.sign) for g in actual_groups) == groups
    assert all(g.source == "effect:one" for g in actual_groups)


@pytest.mark.parametrize("expression", ["1d4*2", "min(1d4,2)", "1d0", "bogus"])
def test_non_additive_or_invalid_dice_fail_before_rng(expression):
    with pytest.raises(ValueError):
        parse_signed_extra_dice(expression, "effect:one")


def test_roll_retains_ordered_faces_sources_and_rng_progress():
    rng = random.Random(91)
    expected = random.Random(91)
    sources = AdvantageSources(advantage=("flag",))
    groups = (
        ExtraDieGroup(2, 4, 1, "bless"),
        ExtraDieGroup(1, 6, -1, "bane"),
    )
    result = roll_attack_dice(rng, 3, sources, extra_dice=groups)
    raw = (expected.randint(1, 20), expected.randint(1, 20))
    positive = (expected.randint(1, 4), expected.randint(1, 4))
    negative = (expected.randint(1, 6),)
    assert result.d20.faces == raw
    assert result.d20.kept_index == raw.index(max(raw))
    assert result.extra_rolls[0].faces == positive
    assert result.extra_rolls[1].faces == negative
    assert result.total == max(raw) + 3 + sum(positive) - sum(negative)
    assert rng.getstate() == expected.getstate()


def test_forced_d20_still_draws_extra_die_only():
    rng = random.Random(3)
    expected = random.Random(3)
    result = roll_attack_dice(
        rng,
        0,
        AdvantageSources(),
        extra_dice=(ExtraDieGroup(1, 4, 1, "bless"),),
        forced_natural=20,
    )
    assert result.d20.faces == (20,)
    assert result.d20.forced
    assert result.extra_rolls[0].faces == (expected.randint(1, 4),)
    assert rng.getstate() == expected.getstate()


def test_hit_precedence_and_ac_equality():
    assert resolve_attack_hit(1, 100, 13, critical_threshold=1).reason == "natural_1"
    assert not resolve_attack_hit(1, 100, 13).is_hit
    assert resolve_attack_hit(20, -100, 13).is_crit
    assert resolve_attack_hit(10, 13, 13).is_hit
    assert not resolve_attack_hit(10, 12, 13).is_hit
    assert resolve_attack_hit(19, 13, 13, auto_crit_on_hit=True).is_crit
    assert not resolve_attack_hit(19, 12, 13, auto_crit_on_hit=True).is_crit


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ((), Fraction(11, 20)),
        ((ExtraDieGroup(1, 4, 1, "bless"),), Fraction(54, 80)),
        ((ExtraDieGroup(1, 4, -1, "bane"),), Fraction(34, 80)),
    ],
)
def test_exact_odds_include_natural_twenty_and_signed_extra(extra, expected):
    assert exact_attack_odds(3, 13, AdvantageSources(), extra_dice=extra) == expected


def test_exact_odds_advantage_disadvantage_and_cancel():
    advantage = AdvantageSources(advantage=("flag",))
    disadvantage = AdvantageSources(disadvantage=("flag",))
    both = AdvantageSources(advantage=("flag",), disadvantage=("flag",))
    assert exact_attack_odds(3, 13, advantage) == Fraction(319, 400)
    assert exact_attack_odds(3, 13, disadvantage) == Fraction(121, 400)
    assert exact_attack_odds(3, 13, both) == Fraction(11, 20)


def test_invalid_group_rejected_without_rng_draw():
    rng = random.Random(4)
    before = rng.getstate()
    with pytest.raises(ValueError):
        ExtraDieGroup(0, 4, 1, "bless")
    assert rng.getstate() == before


def test_dice_and_hit_fact_checks_are_independent():
    assert attack_dice_fact_check(None, ()) == ("advantage_sources",)
    assert attack_dice_fact_check(AdvantageSources(), None) == ("extra_dice",)
    assert attack_hit_fact_check(None, 13, 20) == ("attack_modifier",)
    assert attack_hit_fact_check(3, None, 20) == ("effective_ac",)
    assert attack_hit_fact_check(3, 13, None) == ("critical_threshold",)
    assert attack_dice_fact_check(AdvantageSources(), ()) == ()
    assert attack_hit_fact_check(3, 13, 20) == ()


def test_bound_bless_bane_keep_independent_instance_sources():
    """Use the bound spell effects, including their four sibling attack keys."""
    loader = BundledAssetLoader()
    effects = []
    for slug in ("bless", "bane"):
        spell = loader.get_spell(slug)
        assert spell is not None
        bound = spell.passive_effects[0]
        effects.append(
            ActiveEffect(
                id=bound.id,
                name=slug,
                origin=f"cast:{slug}",
                target_id="char:hero",
                effect_instance_id=f"instance:{slug}",
                changes=[
                    ActiveEffectChange(key=change.key, mode="add", value=change.value)
                    for change in bound.changes
                ],
            )
        )
    damage, save, check = {}, {}, {}
    assert _fold_active_effect_changes(effects, damage, save, check)
    assert damage["passive_to_hit_bonus"] == "1d4 -1d4"
    assert damage["passive_to_hit_bonus_sources"] == [
        ("instance:bless", "+1d4"),
        ("instance:bane", "-1d4"),
    ]
    terms = sourced_attack_bonus_terms(
        damage["passive_to_hit_bonus"],
        tuple(damage["passive_to_hit_bonus_sources"]),
        "aggregate",
    )
    actual = _roll_attack_bonus(random.Random(9), 3, AdvantageSources(), terms)
    assert [roll.group.source for roll in actual.extra_rolls] == [
        "instance:bless",
        "instance:bane",
    ]
    assert [roll.group.sign for roll in actual.extra_rolls] == [1, -1]


def test_non_additive_legacy_expression_keeps_roll_semantics():
    rng = random.Random(17)
    expected = random.Random(17)
    result = _roll_attack_bonus(
        rng,
        3,
        AdvantageSources(),
        (("legacy", "max(1d4, 2) * 2"),),
    )
    natural = expected.randint(1, 20)
    face = expected.randint(1, 4)
    assert result.total == natural + 3 + max(face, 2) * 2
    assert result.extra_rolls == ()
    assert rng.getstate() == expected.getstate()


def test_sourced_bonus_rejects_conflicting_aggregate():
    with pytest.raises(ValueError, match="disagrees"):
        sourced_attack_bonus_terms("1d4", (("instance:bless", "-1d4"),), "legacy")


def test_public_activity_attack_emits_signed_instance_faces():
    loader = BundledAssetLoader()
    weapon = loader.get_weapon("dagger")
    assert weapon is not None
    activity = next(item for item in weapon.activities if item.kind == "attack")
    attacker = Combatant(
        entity_id="char:hero",
        entity_type="Character",
        name="Hero",
        initiative=10,
        hp_current=20,
        hp_max=20,
    )
    target = Combatant(
        entity_id="mon:target",
        entity_type="Monster",
        name="Target",
        initiative=1,
        hp_current=40,
        hp_max=40,
        ac=15,
    )
    events = []
    ctx = ActivityResolutionContext(
        rng=random.Random(8),
        caster=attacker,
        targets=[target],
        event_emitter=events.append,
        caster_abilities={"str": 10, "dex": 16, "con": 10, "int": 10, "wis": 10, "cha": 10},
        caster_proficiency_bonus=2,
        caster_level=1,
        passive_attack_bonus={attacker.entity_id: "1d4 -1d4"},
        passive_attack_bonus_sources={
            attacker.entity_id: (("instance:bless", "+1d4"), ("instance:bane", "-1d4"))
        },
    )
    resolve_activity(activity, ctx, weapon=weapon)
    roll = next(event for event in events if isinstance(event, AttackRolled))
    assert roll.roll_detail is not None
    dice = [
        modifier for modifier in roll.roll_detail.modifiers if isinstance(modifier, RollDieModifier)
    ]
    assert [(die.source, die.sides, die.value) for die in dice] == [
        ("instance:bless", 4, dice[0].face),
        ("instance:bane", 4, -dice[1].face),
    ]
    assert roll.roll_total == roll.natural + roll.modifier + sum(die.value for die in dice)
