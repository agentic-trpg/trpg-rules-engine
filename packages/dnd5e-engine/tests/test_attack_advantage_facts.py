"""Directional fact checks for the admitted attack advantage stage."""

import random
from types import SimpleNamespace

import pytest
from dnd5e_srd_data.loader import BundledAssetLoader, MemoryAssetLoader
from dnd5e_srd_data.schema.common import AttackActivity

import dnd5e_engine.attack_advantage as attack_advantage
from dnd5e_engine.activities.context import ActivityResolutionContext
from dnd5e_engine.activities.d20 import resolve_mode
from dnd5e_engine.attack_advantage import (
    AttackVisualEffectFact,
    attack_advantage_fact_needs,
    attack_advantage_sight_values,
    attack_advantage_sources,
    empty_position_advantage_fact_needs,
    empty_position_advantage_sight_values,
    empty_position_advantage_sources,
    faerie_fire_attack_fact_target,
    faerie_fire_attack_sources,
    faerie_fire_binding_failure,
)
from dnd5e_engine.evaluation_check_facts import CreatureSightFact, CreatureSightNeed
from dnd5e_engine.types.combat import Combatant
from dnd5e_engine.types.effects import ActiveEffect, ActiveEffectChange


def _need(observer: str, source: str) -> CreatureSightNeed:
    return CreatureSightNeed(observer_id=observer, source_id=source)


def _fact(observer: str, source: str, visible: bool) -> CreatureSightFact:
    return CreatureSightFact(need=_need(observer, source), visible=visible)


def _inputs() -> tuple[SimpleNamespace, SimpleNamespace]:
    actor = SimpleNamespace(entity_id="attacker", conditions=[])
    target = SimpleNamespace(entity_id="target")
    plan = SimpleNamespace(
        actor=actor,
        target=target,
        weapon=None,
        distance_ft=5,
        activity=SimpleNamespace(
            attack=SimpleNamespace(type=SimpleNamespace(value="melee", classification="weapon"))
        ),
    )
    snapshot = SimpleNamespace(effect_states=())
    return snapshot, plan


@pytest.mark.parametrize(
    ("forward", "reverse"),
    [(True, True), (True, False), (False, True), (False, False)],
)
def test_directional_sight_is_independent(forward: bool, reverse: bool) -> None:
    snapshot, plan = _inputs()
    facts = (_fact("attacker", "target", forward), _fact("target", "attacker", reverse))

    assert attack_advantage_fact_needs(snapshot, plan, facts) == ()
    values = attack_advantage_sight_values(snapshot, plan, facts)

    assert values is not None
    assert (values.attacker_sees_target, values.target_sees_attacker) == (forward, reverse)


def test_missing_false_and_conflicting_sight_are_distinct() -> None:
    snapshot, plan = _inputs()
    false_forward = _fact("attacker", "target", False)
    false_reverse = _fact("target", "attacker", False)

    assert attack_advantage_fact_needs(snapshot, plan, (false_forward,)) == (
        _need("target", "attacker"),
    )
    assert attack_advantage_sight_values(snapshot, plan, (false_forward,)) is None
    assert attack_advantage_sight_values(snapshot, plan, (false_forward, false_reverse)) is not None
    assert (
        attack_advantage_sight_values(
            snapshot, plan, (false_forward, _fact("attacker", "target", True), false_reverse)
        )
        is None
    )
    assert (
        attack_advantage_sight_values(
            snapshot, plan, (false_forward, false_reverse, _fact("other", "attacker", True))
        )
        is None
    )


def test_target_sight_pair_can_also_be_fear_source() -> None:
    snapshot, plan = _inputs()
    plan.actor.conditions = [
        SimpleNamespace(condition="frightened", source_effect_id=None, source_entity_id="target")
    ]
    facts = (_fact("attacker", "target", True), _fact("target", "attacker", False))
    assert attack_advantage_fact_needs(snapshot, plan) == (
        _need("attacker", "target"),
        _need("target", "attacker"),
    )
    values = attack_advantage_sight_values(snapshot, plan, facts)
    assert values is not None
    assert values.fear_source_visible


def test_target_sight_pair_can_also_be_adjacent_hostile(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot, plan = _inputs()
    plan.activity.attack.type.value = "ranged"
    plan.participants = (plan.target,)
    snapshot.combat_state = SimpleNamespace(
        party_ids=("attacker",), encounter_ids=("target",), dead_ids=(), actor_zone={}
    )
    snapshot.scene_state = SimpleNamespace(grid=SimpleNamespace(model_dump=lambda: {}))
    monkeypatch.setattr(attack_advantage.GridScene, "model_validate", lambda _: object())
    monkeypatch.setattr(attack_advantage, "GridTopology", lambda _: object())
    monkeypatch.setattr(
        attack_advantage.attack_rules,
        "hostile_adjacent_to_attacker",
        lambda actor, participants, *, can_see, **_: can_see(plan.target, actor),
    )
    facts = (_fact("attacker", "target", False), _fact("target", "attacker", True))
    assert attack_advantage_fact_needs(snapshot, plan) == (
        _need("attacker", "target"),
        _need("target", "attacker"),
    )
    values = attack_advantage_sight_values(snapshot, plan, facts)
    assert values is not None
    assert values.adjacent_enemy_sees_attacker


def test_empty_position_needs_no_target_sight_but_keeps_fear() -> None:
    snapshot, plan = _inputs()
    assert faerie_fire_attack_fact_target(plan) == "target"
    del plan.target
    assert faerie_fire_attack_fact_target(plan) is None
    plan.actor.conditions = [
        SimpleNamespace(condition="frightened", source_effect_id=None, source_entity_id="fear")
    ]
    assert empty_position_advantage_fact_needs(snapshot, plan) == (_need("attacker", "fear"),)
    assert empty_position_advantage_sight_values(snapshot, plan, ()) is None
    values = empty_position_advantage_sight_values(
        snapshot, plan, (_fact("attacker", "fear", False),)
    )
    assert values is not None
    assert not values.fear_source_visible


def test_empty_position_collects_only_attacker_and_range_causes() -> None:
    weapon = BundledAssetLoader().get_weapon("longbow")
    assert weapon is not None
    activity = next(a for a in weapon.activities if isinstance(a, AttackActivity))
    actor = Combatant(
        entity_id="attacker",
        entity_type="Character",
        name="Attacker",
        initiative=10,
        hp_current=20,
        hp_max=20,
    )
    calls: list[str] = []

    def effects(actor_id: str) -> tuple[ActiveEffect, ...]:
        """Reject accidental reads of a fabricated target's effects."""
        calls.append(actor_id)
        assert actor_id == "attacker"
        return (_flag_effect("flags.advantage.attack", target_id="attacker"),)

    ctx = ActivityResolutionContext(
        rng=random.Random(3),
        caster=actor,
        targets=[],
        event_emitter=lambda _: None,
        caster_abilities={"str": 16, "dex": 14},
        attack_active_effects=effects,
        attacker_conditions=["poisoned"],
        target_beyond_normal_range={"": True},
        target_help_advantage={"": True},
        attacker_vex_advantage={"": True},
        target_dodging={"": True},
    )
    sources = empty_position_advantage_sources(
        activity,
        ctx,
        weapon,
        distance_ft=200,
        governing_ability="str",
        heavy_disadvantage=False,
    )
    assert sources.advantage == ("flag:AttackerAttack",)
    assert sources.disadvantage == ("attacker:Poisoned", "unseen", "range:long")
    assert calls == ["attacker"]


def _outline(source_id: str, *, active: bool = True, enabled: bool = True):
    """Represent one fixed World visual row after a Faerie Fire save."""
    return AttackVisualEffectFact(
        source_id=source_id,
        effect_id="outlined",
        spell_id="faerie-fire",
        target_id="target",
        active=active,
        visible_attack_advantage=enabled,
        suppresses_invisible=True,
    )


def test_faerie_fire_uses_visible_active_rows_and_keeps_each_instance() -> None:
    facts = (_outline("visual:one"), _outline("visual:two"))
    result = faerie_fire_attack_sources(facts, target_id="target", attacker_sees_target=True)
    assert result is not None
    assert result.sources.advantage == ("effect",)
    assert result.qualifying_effects == facts
    assert result.suppresses_invisible
    unseen = faerie_fire_attack_sources(facts, target_id="target", attacker_sees_target=False)
    assert unseen is not None
    assert unseen.sources.advantage == ()
    assert unseen.qualifying_effects == ()
    assert unseen.suppresses_invisible


@pytest.mark.parametrize(
    "facts", [(), (_outline("expired", active=False),), (_outline("no-grant", enabled=False),)]
)
def test_faerie_fire_known_empty_expired_and_non_grant_are_not_advantage(facts) -> None:
    result = faerie_fire_attack_sources(facts, target_id="target", attacker_sees_target=True)
    assert result is not None
    assert result.sources.advantage == ()
    assert result.qualifying_effects == ()
    assert result.suppresses_invisible == any(
        fact.active and fact.suppresses_invisible for fact in facts
    )


def test_faerie_fire_missing_wrong_target_and_duplicate_fail_closed() -> None:
    assert faerie_fire_attack_sources(None, target_id="target", attacker_sees_target=True) is None
    with pytest.raises(ValueError, match="wrong target"):
        faerie_fire_attack_sources(
            (_outline("visual:one").model_copy(update={"target_id": "other"}),),
            target_id="target",
            attacker_sees_target=True,
        )
    with pytest.raises(ValueError, match="duplicate"):
        faerie_fire_attack_sources(
            (_outline("visual:one"), _outline("visual:one")),
            target_id="target",
            attacker_sees_target=True,
        )


def test_faerie_fire_source_requires_reviewed_bound_spell() -> None:
    facts = (_outline("visual:one"),)
    assert faerie_fire_binding_failure(facts, BundledAssetLoader()) is None
    assert faerie_fire_binding_failure((), MemoryAssetLoader()) is None
    assert faerie_fire_binding_failure(facts, MemoryAssetLoader()) is not None


def _roll_sources(
    *,
    advantage_count: int = 0,
    disadvantage_count: int = 0,
    extra_effects: tuple[ActiveEffect, ...] = (),
):
    """Use a bound weapon activity and independent active source families."""
    weapon = BundledAssetLoader().get_weapon("longsword")
    assert weapon is not None
    activity = next(a for a in weapon.activities if isinstance(a, AttackActivity))
    actor = Combatant(
        entity_id="attacker",
        entity_type="Character",
        name="Attacker",
        initiative=10,
        hp_current=20,
        hp_max=20,
    )
    target = Combatant(
        entity_id="target",
        entity_type="Monster",
        name="Target",
        initiative=1,
        hp_current=20,
        hp_max=20,
    )
    effects = (
        ActiveEffect(
            id="flag:adv",
            name="flag:adv",
            origin="test",
            target_id="attacker",
            changes=[ActiveEffectChange(key="flags.advantage.attack", mode="override", value=True)],
        ),
        ActiveEffect(
            id="flag:dis",
            name="flag:dis",
            origin="test",
            target_id="attacker",
            changes=[
                ActiveEffectChange(key="flags.disadvantage.attack", mode="override", value=True)
            ],
        ),
    )
    ctx = ActivityResolutionContext(
        rng=random.Random(7),
        caster=actor,
        targets=[target],
        event_emitter=lambda _: None,
        caster_abilities={"str": 16, "dex": 14},
        active_effects=tuple(
            e
            for e, include in zip(
                effects, (advantage_count > 0, disadvantage_count > 0), strict=True
            )
            if include
        )
        + extra_effects,
        attacker_unseen_by={"target": advantage_count >= 2},
        target_help_advantage={"target": advantage_count >= 3},
        attacker_vex_advantage={"target": advantage_count >= 4},
        attacker_conditions=["poisoned"] if disadvantage_count >= 2 else [],
        target_unseen={"target": disadvantage_count >= 3},
        attacker_sapped=disadvantage_count >= 4,
    )
    return attack_advantage_sources(
        activity,
        ctx,
        target,
        weapon,
        distance_ft=5,
        target_conditions=[],
        governing_ability="str",
        heavy_disadvantage=False,
    )


def _flag_effect(key: str, *, target_id: str, disabled: bool = False) -> ActiveEffect:
    """Supply one actual active-effect key to the established collector."""
    return ActiveEffect(
        id=f"effect:{key}:{target_id}",
        name=key,
        origin="test",
        target_id=target_id,
        disabled=disabled,
        changes=[ActiveEffectChange(key=key, mode="override", value=True)],
    )


def test_distinct_effect_rule_keys_and_disabled_exception() -> None:
    sources = _roll_sources(
        advantage_count=1,
        extra_effects=(
            _flag_effect("flags.advantage.attack.strength", target_id="attacker"),
            _flag_effect("flags.advantage.attack_against", target_id="target"),
            _flag_effect("flags.advantage.attack_against", target_id="other"),
            _flag_effect("flags.disadvantage.attack", target_id="attacker", disabled=True),
        ),
    )
    assert sources.advantage == (
        "flag:AttackerAttack",
        "flag:AttackerStrengthAttack",
        "flag:TargetAttackAgainst",
    )
    assert sources.disadvantage == ()


@pytest.mark.parametrize("count", [0, 1, 2, 3, 4])
def test_independent_advantage_sources_retain_each_cause(count: int) -> None:
    sources = _roll_sources(advantage_count=count)
    assert sources.advantage == ("flag:AttackerAttack", "unseen", "help", "trait:Vex")[:count]
    assert resolve_mode(sources) == ("normal" if count == 0 else "advantage")


@pytest.mark.parametrize("count", [0, 1, 2, 3, 4])
def test_independent_disadvantage_sources_retain_each_cause(count: int) -> None:
    sources = _roll_sources(disadvantage_count=count)
    assert (
        sources.disadvantage
        == ("flag:AttackerDisadvantage", "attacker:Poisoned", "unseen", "trait:Sap")[:count]
    )
    assert resolve_mode(sources) == ("normal" if count == 0 else "disadvantage")


@pytest.mark.parametrize("advantage_count,disadvantage_count", [(1, 1), (3, 1), (1, 3), (4, 4)])
def test_opposing_sources_cancel_without_erasing_reasons(
    advantage_count: int, disadvantage_count: int
) -> None:
    sources = _roll_sources(advantage_count=advantage_count, disadvantage_count=disadvantage_count)
    assert len(sources.advantage) == advantage_count
    assert len(sources.disadvantage) == disadvantage_count
    assert resolve_mode(sources) == "normal"
