"""RUO-104 exact attack dice, provenance, hit order and read-only odds."""

import asyncio
import random
from dataclasses import replace
from fractions import Fraction
from itertools import product

import pytest
from dnd5e_srd_data.loader import BundledAssetLoader

from dnd5e_engine.activities import attack as attack_module
from dnd5e_engine.activities.attack import _roll_attack_bonus, sourced_attack_bonus_terms
from dnd5e_engine.activities.context import ActivityResolutionContext
from dnd5e_engine.activities.d20 import (
    AdvantageSources,
    ExtraDieGroup,
    attack_dice_fact_check,
    attack_hit_fact_check,
    attack_hit_static_fact_check,
    exact_attack_odds,
    parse_signed_extra_dice,
    resolve_attack_hit,
    roll_attack_dice,
)
from dnd5e_engine.activities.resolver import resolve_activity
from dnd5e_engine.evaluation import evaluate
from dnd5e_engine.evaluation_attack import AttackDiceStage, attack_resolution_fact_needs
from dnd5e_engine.evaluation_contracts import CombatIntentPayload, RuleEvaluationRequest
from dnd5e_engine.evaluation_preflight import EmptyAttackPlan, prepare_attack
from dnd5e_engine.evaluation_rng import RNGContext, RNGState
from dnd5e_engine.evaluation_ruleset import ruleset_binding
from dnd5e_engine.evaluation_snapshot import capture_combat_snapshot
from dnd5e_engine.evaluation_state import InventoryState
from dnd5e_engine.events import AttackRolled, RollDieModifier
from dnd5e_engine.orchestrator import _fold_active_effect_changes
from dnd5e_engine.specs import GridScene
from dnd5e_engine.types.combat import Combatant
from dnd5e_engine.types.effects import ActiveEffect, ActiveEffectChange
from tests.evaluation_support import FOE, HERO, WEAPON, synthetic_combat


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


def test_admitted_empty_position_has_no_dice_or_hit_fact_dependencies(monkeypatch):
    """A caller can resolve an admitted empty cell without touching its RNG."""
    rng = random.Random(17)
    before = rng.getstate()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("empty position must not prepare dice or hit facts")

    monkeypatch.setattr(attack_module, "attack_dice_fact_check", forbidden)
    monkeypatch.setattr(attack_module, "attack_hit_fact_check", forbidden)
    outcome = resolve_attack_hit(None, None, None, empty_position=True)
    assert (outcome.is_hit, outcome.is_crit, outcome.reason) == (False, False, "empty_position")
    assert rng.getstate() == before
    with pytest.raises(ValueError, match="cannot carry attack dice"):
        resolve_attack_hit(10, None, None, empty_position=True)
    with pytest.raises(ValueError, match="natural d20"):
        resolve_attack_hit(None, None, None)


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


@pytest.mark.parametrize(
    "sources",
    [
        AdvantageSources(),
        AdvantageSources(advantage=("flag",)),
        AdvantageSources(disadvantage=("flag",)),
        AdvantageSources(advantage=("flag",), disadvantage=("flag",)),
    ],
)
def test_mixed_extra_die_probability_matches_independent_enumeration(sources):
    """Enumerate raw faces independently of the probability convolution."""
    groups = (ExtraDieGroup(2, 4, 1, "bless"), ExtraDieGroup(1, 6, -1, "bane"))
    if sources.advantage and not sources.disadvantage:
        d20_outcomes = [max(a, b) for a, b in product(range(1, 21), repeat=2)]
    elif sources.disadvantage and not sources.advantage:
        d20_outcomes = [min(a, b) for a, b in product(range(1, 21), repeat=2)]
    else:
        d20_outcomes = list(range(1, 21))
    extras = [
        sum(positive) - negative
        for *positive, negative in product(range(1, 5), range(1, 5), range(1, 7))
    ]
    hits = sum(
        natural == 20 or (natural != 1 and natural + 2 + extra >= 17)
        for natural in d20_outcomes
        for extra in extras
    )
    assert exact_attack_odds(2, 17, sources, extra_dice=groups) == Fraction(
        hits, len(d20_outcomes) * len(extras)
    )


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
    assert attack_hit_fact_check(0, 0, 20) == ()
    assert attack_hit_static_fact_check(None, 20) == ("effective_ac",)
    assert attack_hit_static_fact_check(13, None) == ("critical_threshold",)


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


def test_public_activity_attack_emits_signed_instance_faces(monkeypatch):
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
    checked: list[tuple[str, object]] = []
    original_dice_check = attack_module.attack_dice_fact_check
    original_hit_check = attack_module.attack_hit_fact_check

    def check_dice(sources, extra_dice):
        checked.append(("dice", tuple(extra_dice)))
        return original_dice_check(sources, extra_dice)

    def check_hit(modifier, ac, threshold):
        checked.append(("hit", (modifier, ac, threshold)))
        return original_hit_check(modifier, ac, threshold)

    monkeypatch.setattr(attack_module, "attack_dice_fact_check", check_dice)
    monkeypatch.setattr(attack_module, "attack_hit_fact_check", check_hit)
    resolve_activity(activity, ctx, weapon=weapon)
    assert [stage for stage, _ in checked] == ["dice", "hit"]
    assert [(group.source, group.sign) for group in checked[0][1]] == [
        ("instance:bless", 1),
        ("instance:bane", -1),
    ]
    assert checked[1][1][1:] == (15, 20)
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

    # A missing hit dependency is found before this attack consumes RNG.
    rejecting_rng = random.Random(8)
    before = rejecting_rng.getstate()
    rejecting_ctx = replace(
        ctx,
        rng=rejecting_rng,
        targets=[target.model_copy(deep=True)],
        event_emitter=lambda _event: None,
    )
    monkeypatch.setattr(attack_module, "attack_hit_fact_check", lambda *_facts: ("effective_ac",))
    with pytest.raises(ValueError, match="attack hit facts are incomplete"):
        resolve_activity(activity, rejecting_ctx, weapon=weapon)
    assert rejecting_rng.getstate() == before


def test_formal_attack_invokes_dice_and_hit_checks(monkeypatch):
    _handle, live = synthetic_combat(ac=15)
    snapshot = capture_combat_snapshot(
        live,
        resource_state=None,
        casting_state=None,
        inventory_state=InventoryState(entries=()),
        grid=GridScene(width=3, height=3),
        world_version=7,
        combat_id="combat:synthetic",
    )
    request = RuleEvaluationRequest(
        schema_version="engine-evaluation/24",
        session_id=live.session_id,
        command_id="command:ruo104-checks",
        operation_kind="combat.intent",
        actor_id=HERO,
        payload=CombatIntentPayload(intent_type="attack", weapon_id=WEAPON, target_id=FOE),
        state_snapshot=snapshot,
        ruleset_binding=ruleset_binding(live.ruleset_loader),
        rng_context=RNGContext(stream_id="main", version=3, state=RNGState.capture(live.rng)),
    )
    observed = []
    original_dice = attack_module.attack_dice_fact_check
    original_hit = attack_module.attack_hit_fact_check

    def check_dice(sources, dice):
        observed.append("dice")
        return original_dice(sources, dice)

    def check_hit(modifier, ac, threshold):
        observed.append("hit")
        return original_hit(modifier, ac, threshold)

    monkeypatch.setattr(attack_module, "attack_dice_fact_check", check_dice)
    monkeypatch.setattr(attack_module, "attack_hit_fact_check", check_hit)
    result = asyncio.run(evaluate(request, loader=live.ruleset_loader))
    assert result.status == "accepted", result.error
    assert observed == ["dice", "hit"]
    assert any(isinstance(event, AttackRolled) for event in result.proposed_events)


def test_resolution_fact_needs_name_exact_owners_and_reuse_known_empty_lists():
    """Fixed 102/103 results leave only uncovered effect owners to fetch."""
    _handle, live = synthetic_combat(ac=15)
    snapshot = capture_combat_snapshot(
        live,
        resource_state=None,
        casting_state=None,
        inventory_state=InventoryState(entries=()),
        grid=GridScene(width=3, height=3),
        world_version=7,
        combat_id="combat:synthetic",
    )
    intent = CombatIntentPayload(intent_type="attack", weapon_id=WEAPON, target_id=FOE)
    admission = prepare_attack(snapshot, HERO, intent, live.ruleset_loader, common_weapons=True)
    assert admission.status == "accepted"
    assert admission.plan is not None
    plan = admission.plan
    known_dice = AttackDiceStage(status="known", mode="normal")

    unknown = attack_resolution_fact_needs(
        snapshot,
        plan,
        None,
        covered_effect_owner_ids=frozenset(),
        gate_can_continue=True,
    )
    assert unknown.dice_mode_target_id == FOE
    assert unknown.dice_effect_owner_ids == (HERO,)
    assert unknown.hit_effect_owner_ids == (HERO, FOE)

    actor_covered = attack_resolution_fact_needs(
        snapshot,
        plan,
        known_dice,
        covered_effect_owner_ids=frozenset({HERO}),
        gate_can_continue=True,
    )
    assert actor_covered.dice_mode_target_id is None
    assert actor_covered.dice_effect_owner_ids == ()
    assert actor_covered.hit_effect_owner_ids == (FOE,)

    complete = attack_resolution_fact_needs(
        snapshot,
        plan,
        known_dice,
        covered_effect_owner_ids=frozenset({HERO, FOE}),
        gate_can_continue=True,
    )
    assert complete.dice_effect_owner_ids == complete.hit_effect_owner_ids == ()
    assert plan.actor.ac == next(
        actor.ac for actor in snapshot.character_states if actor.entity_id == HERO
    )
    assert plan.target.ac == next(
        actor.ac for actor in snapshot.character_states if actor.entity_id == FOE
    )
    assert plan.cover_ac_bonus == 0
    assert plan.activity.attack.critical.threshold in (None, 20)
    assert plan.distance_ft is not None
    with pytest.raises(ValueError, match="available attack dice stage"):
        attack_resolution_fact_needs(
            snapshot,
            plan,
            AttackDiceStage(status="unavailable"),
            covered_effect_owner_ids=frozenset({HERO, FOE}),
            gate_can_continue=True,
        )
    stale_plan = replace(plan, target=plan.target.model_copy(update={"entity_id": "missing"}))
    with pytest.raises(ValueError, match="does not match current snapshot"):
        attack_resolution_fact_needs(
            snapshot,
            stale_plan,
            known_dice,
            covered_effect_owner_ids=frozenset({HERO, FOE}),
            gate_can_continue=True,
        )
    assert (
        attack_resolution_fact_needs(
            snapshot,
            plan,
            known_dice,
            covered_effect_owner_ids=frozenset(),
            gate_can_continue=False,
        )
        == complete
    )

    empty = EmptyAttackPlan(
        actor=plan.actor,
        weapon=plan.weapon,
        activity=plan.activity,
        target_cell="1,1",
        distance_ft=5,
        range_bands_ft=plan.range_bands_ft,
        participants=plan.participants,
        action_grant=plan.action_grant,
    )
    assert (
        attack_resolution_fact_needs(
            snapshot,
            empty,
            None,
            covered_effect_owner_ids=frozenset(),
            gate_can_continue=True,
        )
        == complete
    )


def _dice_bonus_activity_context(extra: str):
    """Construct a typed direct Activity attack with a legal dice-valued bonus."""
    weapon = BundledAssetLoader().get_weapon("dagger")
    assert weapon is not None
    original = next(item for item in weapon.activities if item.kind == "attack")
    activity = original.model_copy(
        update={"attack": original.attack.model_copy(update={"bonus": "1d4"})}
    )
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
        ac=999,
    )
    events = []
    rng = random.Random(7)
    ctx = ActivityResolutionContext(
        rng=rng,
        caster=attacker,
        targets=[target],
        event_emitter=events.append,
        caster_abilities={"str": 10, "dex": 16, "con": 10, "int": 10, "wis": 10, "cha": 10},
        caster_proficiency_bonus=2,
        caster_level=1,
        passive_attack_bonus={attacker.entity_id: extra},
    )
    return activity, weapon, ctx, rng, events


def test_dice_valued_bound_attack_bonus_keeps_existing_rng_order():
    activity, weapon, ctx, rng, events = _dice_bonus_activity_context("1d6")
    expected = random.Random(7)
    bound_bonus = expected.randint(1, 4)
    natural = expected.randint(1, 20)
    extra = expected.randint(1, 6)
    assert natural != 20
    resolve_activity(activity, ctx, weapon=weapon)
    rolled = next(event for event in events if isinstance(event, AttackRolled))
    assert rolled.natural == natural
    assert rolled.roll_total == natural + rolled.modifier + extra
    assert rolled.modifier == bound_bonus + 3 + 2  # DEX and proficiency
    assert rng.getstate() == expected.getstate()


def test_invalid_extra_formula_precedes_bound_bonus_rng():
    activity, weapon, ctx, rng, _events = _dice_bonus_activity_context("1d0")
    before = rng.getstate()
    with pytest.raises(ValueError):
        resolve_activity(activity, ctx, weapon=weapon)
    assert rng.getstate() == before


def test_missing_ac_precedes_bound_bonus_rng_with_synthetic_missing_fact(monkeypatch):
    # Formal snapshots require AC; this test double checks the local call order.
    activity, weapon, ctx, rng, _events = _dice_bonus_activity_context("1d6")
    before = rng.getstate()
    monkeypatch.setattr(attack_module, "_target_effective_ac", lambda *_args: None)
    with pytest.raises(ValueError, match="attack hit facts are incomplete"):
        resolve_activity(activity, ctx, weapon=weapon)
    assert rng.getstate() == before
