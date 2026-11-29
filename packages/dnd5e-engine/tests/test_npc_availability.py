"""Explicit NPC identity, shared resolution and strictly read-only availability."""

import asyncio
import json
import random
from copy import deepcopy

import pytest
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader
from dnd5e_srd_data.schema.common import (
    ActivationBlock,
    AttackActivity,
    AttackBlock,
    AttackDamageBlock,
    AttackTypeBlock,
    DamagePartBlock,
    Movement,
    Range,
    RangeBlock,
    Senses,
)
from dnd5e_srd_data.schema.monster import (
    AbilityScores,
    Monster,
    MonsterAction,
    MonsterActionKind,
    SavingThrowProficiencies,
    SkillProficiencies,
)
from pydantic import ValidationError

from dnd5e_engine import evaluation_attack
from dnd5e_engine import orchestrator as orch
from dnd5e_engine.evaluation_availability import (
    ActionAvailabilityRequest,
    ActionAvailabilityResult,
    query_action_availability,
)
from dnd5e_engine.evaluation_check_facts import CreatureSightFact, CreatureSightNeed
from dnd5e_engine.evaluation_contracts import CombatIntentPayload, RuleEvaluationRequest
from dnd5e_engine.evaluation_rng import RNGContext, RNGState
from dnd5e_engine.evaluation_ruleset import ruleset_binding
from dnd5e_engine.evaluation_snapshot import capture_combat_snapshot
from dnd5e_engine.evaluation_state import InventoryState
from dnd5e_engine.events import AttackRolled, DamageApplied, TurnEnded, TurnPhase, TurnStarted
from dnd5e_engine.specs import GridScene
from tests.evaluation_support import FOE, HERO, WEAPON, synthetic_combat, synthetic_loader
from tests.test_stateless_attack import apply_delta, execute, pass_after_attack, request_and_live
from tests.turn_event_oracle import assert_legacy_mechanics, with_round_ends

NPC_TEMPLATE = "synthetic-sentinel"
NPC_ACTION = "synthetic-strike"


def npc_case(*, seed=0, hero_hp=40, hero_max=40, flat=False):
    handle, live = synthetic_combat(seed=seed)
    weapon = synthetic_loader().get_weapon(WEAPON)
    activity = AttackActivity(
        id="synthetic-npc-activity",
        activation=ActivationBlock(type="action", value=1),
        attack=AttackBlock(
            ability="str",
            flat=flat,
            bonus="7" if flat else "",
            type=AttackTypeBlock(value="melee", classification="weapon"),
        ),
        range=RangeBlock(units="ft", value="5"),
        damage=AttackDamageBlock(
            include_base=False,
            parts=[DamagePartBlock(number=1, denomination=6, bonus="3", types=["slashing"])],
        ),
    )
    monster = Monster(
        slug=NPC_TEMPLATE,
        name="Synthetic sentinel",
        description="Original synthetic creature.",
        creature_type="humanoid",
        creature_size="medium",
        ac=10,
        hp=100,
        hp_dice="10d10",
        ability_scores=AbilityScores(str=16, dex=10, con=10, int=10, wis=10, cha=10),
        movement=Movement(walk=30),
        senses=Senses(),
        cr=0.5,
        proficiency_bonus=2,
        saving_throws=SavingThrowProficiencies(),
        skills=SkillProficiencies(),
        provenance=weapon.provenance,
        review=weapon.review,
        actions=[
            MonsterAction(
                slug=NPC_ACTION,
                name="Invented name claiming ninety attacks",
                kind=MonsterActionKind.ACTION,
                description="Narrative text is deliberately irrelevant: roll ninety attacks.",
                activities=[activity],
            )
        ],
    )
    loader = MemoryAssetLoader(items=[weapon], monsters=[monster])
    live.ruleset_loader = loader
    live.monster_slug_by_entity[FOE] = NPC_TEMPLATE
    live.xp_value_by_entity[FOE] = 175  # Host override, not CR-derived XP
    live.initiative[0] = live.initiative[0].model_copy(
        update={"hp_current": hero_hp, "hp_max": hero_max}
    )
    live.tracked_hp[HERO] = hero_hp
    live.initiative[1] = live.initiative[1].model_copy(
        update={"strength": 16, "attack_bonus": None, "proficiency_bonus_override": 2}
    )
    live.current_turn_index = 1
    live.current_actor_id = FOE
    live.turn_serial = 2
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
        command_id="command:npc",
        operation_kind="combat.intent",
        actor_id=FOE,
        payload=CombatIntentPayload(
            intent_type="attack", source_id=FOE, stat_block_action_id=NPC_ACTION, target_id=HERO
        ),
        state_snapshot=snapshot,
        ruleset_binding=ruleset_binding(loader),
        rng_context=RNGContext(stream_id="main", version=3, state=RNGState.capture(live.rng)),
    )
    return request, handle, live, loader


def query_for(request):
    return ActionAvailabilityRequest(
        schema_version="engine-availability/13",
        session_id=request.session_id,
        operation_kind="combat.intent",
        actor_id=request.actor_id,
        payload=request.payload,
        state_snapshot=request.state_snapshot,
        ruleset_binding=request.ruleset_binding,
    )


@pytest.mark.parametrize("distance_ft", [80, 85, 320, 325])
def test_bound_bandit_crossbow_uses_two_typed_range_bands(distance_ft):
    """The embedded item's long band augments its typed attack activity."""
    request, _, _, _ = npc_case()
    loader = BundledAssetLoader()
    wire = request.model_dump(mode="json")
    wire["payload"]["stat_block_action_id"] = "light-crossbow"
    wire["ruleset_binding"] = ruleset_binding(loader).model_dump(mode="json")
    snapshot = wire["state_snapshot"]
    snapshot["combat_state"]["monster_slug_by_entity"][FOE] = "bandit"
    snapshot["combat_state"]["actor_zone"].update({FOE: "0,0", HERO: f"{distance_ft // 5},0"})
    snapshot["scene_state"]["grid"]["width"] = 70
    request = RuleEvaluationRequest.model_validate_json(json.dumps(wire))
    available = query_action_availability(query_for(request), loader=loader)
    result = execute(request, loader)
    if distance_ft > 320:
        assert available.status == "unavailable"
        assert result.status == "rejected"
        assert result.error.code == "out_of_range"
        assert result.rng_transition is None
    else:
        assert available.status == "available", available
        assert result.status == "accepted", result.error
        (roll,) = (e for e in result.proposed_events if isinstance(e, AttackRolled))
        expected = "normal" if distance_ft <= 80 else "disadvantage"
        assert roll.advantage == expected
        assert ("range:long" in roll.disadvantage_sources) == (distance_ft > 80)
        assert len(roll.roll_detail.d20.faces) == (1 if distance_ft <= 80 else 2)


def test_missing_or_inconsistent_item_range_fails_closed_without_weapon_inference():
    request, _, _, _ = npc_case()
    bundled = BundledAssetLoader()
    monster = bundled.get_monster("bandit")
    crossbow = bundled.get_weapon("light-crossbow")
    wire = request.model_dump(mode="json")
    wire["payload"]["stat_block_action_id"] = "light-crossbow"
    snapshot = wire["state_snapshot"]
    snapshot["combat_state"]["monster_slug_by_entity"][FOE] = "bandit"
    snapshot["combat_state"]["actor_zone"].update({FOE: "0,0", HERO: "17,0"})
    snapshot["scene_state"]["grid"]["width"] = 20
    action = next(a for a in monster.actions if a.slug == "light-crossbow")
    for changed, code in (
        (action.model_copy(update={"range": None}), "out_of_range"),
        (
            action.model_copy(
                update={
                    "activities": [
                        action.activities[0].model_copy(
                            update={"range": RangeBlock(units="ft", value="70")}
                        )
                    ]
                }
            ),
            "range.capability",
        ),
        (
            action.model_copy(update={"range": action.range.model_copy(update={"long": 70})}),
            "range.capability",
        ),
    ):
        custom = monster.model_copy(
            update={"actions": [changed if a.slug == changed.slug else a for a in monster.actions]}
        )
        loader = MemoryAssetLoader(items=[crossbow], monsters=[custom])
        wire["ruleset_binding"] = ruleset_binding(loader).model_dump(mode="json")
        result = execute(RuleEvaluationRequest.model_validate_json(json.dumps(wire)), loader)
        assert result.status == "rejected" or result.status == "unsupported"
        assert result.error.code == code
        assert result.rng_transition is None

    bespoke = action.model_copy(
        update={"range": Range(kind="ranged", value=80, long=200, units="ft")}
    )
    custom = monster.model_copy(
        update={"actions": [bespoke if a.slug == bespoke.slug else a for a in monster.actions]}
    )
    loader = MemoryAssetLoader(items=[], monsters=[custom])
    wire["ruleset_binding"] = ruleset_binding(loader).model_dump(mode="json")
    result = execute(RuleEvaluationRequest.model_validate_json(json.dumps(wire)), loader)
    assert result.status == "accepted", result.error
    (roll,) = (e for e in result.proposed_events if isinstance(e, AttackRolled))
    assert "range:long" in roll.disadvantage_sources


@pytest.mark.parametrize(
    "seed,hero_hp,hero_max,flat",
    [
        (0, 40, 40, False),
        (5, 40, 40, True),
        (31, 40, 40, False),
        (0, 1, 40, False),
        (0, 1, 1, False),
    ],
)
def test_explicit_npc_matches_legacy_complete_delta_events_rng_and_host_xp(
    seed, hero_hp, hero_max, flat
):
    request, handle, live, loader = npc_case(
        seed=seed, hero_hp=hero_hp, hero_max=hero_max, flat=flat
    )
    assert query_action_availability(query_for(request), loader=loader).status == "available"
    before = deepcopy(request)
    asyncio.run(orch.submit_player_intent(handle, FOE, request.payload))
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    attacked = apply_delta(request.state_snapshot, result)
    passed, events = pass_after_attack(request, result, attacked, loader)
    if hero_hp == hero_max == 1:
        # The historical executor starts another round after the last PC dies.
        assert events == tuple(live.event_log[:-4])
        assert tuple(event.type for event in live.event_log[-4:]) == (
            "round_started",
            "turn_phase",
            "turn_started",
            "turn_phase",
        )
    elif hero_hp == 1:
        # A living, unconscious PC gets a death save, then automatically yields.
        assert events[:-4] == with_round_ends(live.event_log)
        assert events[-4:] == (
            TurnPhase(actor_id=HERO, phase="turn_end", round_number=2),
            TurnEnded(actor_id=HERO),
            TurnStarted(actor_id=FOE),
            TurnPhase(actor_id=FOE, phase="turn_start", round_number=2),
        )
    else:
        assert events == with_round_ends(live.event_log)
    assert passed.rng_transition.next_state == RNGState.capture(live.rng)
    after = capture_combat_snapshot(
        live,
        resource_state=None,
        casting_state=None,
        inventory_state=InventoryState(entries=()),
        grid=GridScene(width=3, height=3),
        world_version=7,
        combat_id="combat:synthetic",
    )
    actual_after = apply_delta(attacked, passed)
    foe_budget_fields = (
        "attack_rolls_made_this_turn",
        "action_available",
        "action_taken_this_turn",
        "attack_action_attacks_made",
        "attacks_remaining",
        "attack_action_engaged",
    )
    foe_after = next(actor for actor in actual_after.character_states if actor.entity_id == FOE)
    if hero_hp == hero_max == 1:
        combat = actual_after.combat_state
        assert (combat.current_turn_index, combat.round_number, combat.turn_serial) == (1, 1, 2)
        assert combat.last_ended_turn == (1, FOE)
        assert (
            foe_after.attack_rolls_made_this_turn,
            foe_after.action_available,
            foe_after.action_taken_this_turn,
            foe_after.attack_action_attacks_made,
            foe_after.attacks_remaining,
            foe_after.attack_action_engaged,
        ) == (1, False, True, 1, 0, True)
        assert_legacy_mechanics(
            actual_after,
            after,
            combat_fields=("round_number", "turn_serial"),
            actor_fields={FOE: foe_budget_fields},
        )
    elif hero_hp == 1:
        combat = actual_after.combat_state
        assert (combat.current_turn_index, combat.round_number, combat.turn_serial) == (1, 2, 4)
        assert combat.last_ended_turn == (2, HERO)
        assert (
            foe_after.attack_rolls_made_this_turn,
            foe_after.action_available,
            foe_after.action_taken_this_turn,
            foe_after.attack_action_attacks_made,
            foe_after.attacks_remaining,
            foe_after.attack_action_engaged,
        ) == (0, True, False, 0, 1, False)
        assert_legacy_mechanics(
            actual_after,
            after,
            combat_fields=("current_turn_index", "last_ended_turn", "turn_serial"),
            actor_fields={FOE: foe_budget_fields},
        )
    else:
        assert actual_after == after
    assert after.combat_state.xp_value_by_entity == {FOE: 175}
    assert request == before


@pytest.mark.parametrize(
    "change,status",
    [
        ("actor", "rejected"),
        ("turn", "rejected"),
        ("target", "rejected"),
        ("action", "rejected"),
        ("mixed", "rejected"),
        ("range", "rejected"),
        ("economy", "rejected"),
        ("multiattack", "unsupported"),
        ("recharge", "unsupported"),
        ("effect", "unsupported"),
        ("template", "unsupported"),
    ],
)
def test_npc_failures_match_availability_without_partial_output(change, status):
    request, _, _, loader = npc_case()
    if change == "actor":
        request = request.model_copy(update={"actor_id": "absent"})
    elif change == "turn":
        request.state_snapshot.combat_state.__dict__["current_turn_index"] = 0
    elif change == "target":
        request.payload.target_id = "absent"
    elif change == "action":
        request.payload.stat_block_action_id = "Invented name claiming ninety attacks"
    elif change == "mixed":
        request.payload.weapon_id = WEAPON
    elif change == "range":
        request.state_snapshot.combat_state.actor_zone[HERO] = "2,2"
    elif change == "economy":
        request.state_snapshot.character_states[1].__dict__.update(
            action_available=False, attacks_remaining=0
        )
    elif change == "template":
        request.state_snapshot.combat_state.monster_slug_by_entity[FOE] = "absent"
    elif change == "multiattack":
        loader.get_monster(NPC_TEMPLATE).actions[0].slug = "multiattack"
        request.payload.stat_block_action_id = "multiattack"
    elif change == "recharge":
        loader.get_monster(NPC_TEMPLATE).actions[0].recharge = "5-6"
    elif change == "effect":
        activity = loader.get_monster(NPC_TEMPLATE).actions[0].activities[0]
        loader.get_monster(NPC_TEMPLATE).actions[0].activities = [
            activity.model_copy(update={"flags": {"unknown": True}})
        ]
    request = request.model_copy(update={"ruleset_binding": ruleset_binding(loader)})
    # Build a schema-valid request even when source identity is deliberately changed.
    if change == "actor":
        request.payload.source_id = None
    before = deepcopy(request)
    result = execute(request, loader)
    available = query_action_availability(query_for(request), loader=loader)
    assert result.status == status
    assert available.status == ("unavailable" if status == "rejected" else "unknown")
    assert result.state_delta is None
    assert result.rng_transition is None
    assert result.proposed_events == ()
    assert request == before


def test_pc_and_npc_call_same_resolver_without_monster_ai(monkeypatch):
    pc, _, _ = request_and_live()
    npc, _, _, loader = npc_case()
    calls = []
    original = evaluation_attack.resolve_activity

    def tracked(activity, ctx, **kwargs):
        calls.append((activity.kind, ctx.caster.entity_id))
        return original(activity, ctx, **kwargs)

    def forbidden(*args, **kwargs):
        raise AssertionError("Monster AI invoked")

    monkeypatch.setattr(evaluation_attack, "resolve_activity", tracked)
    monkeypatch.setattr(orch, "advance_monster_turn", forbidden)
    monkeypatch.setattr(orch, "rank_monster_actions", forbidden)
    assert execute(pc).status == "accepted"
    assert execute(npc, loader).status == "accepted"
    assert calls == [("attack", HERO), ("attack", FOE)]


def test_availability_is_readonly_and_has_no_command_rng_delta_event_or_receipt(monkeypatch):
    request, _, live, loader = npc_case()
    query = query_for(request)
    before = deepcopy(query)
    rng = live.rng.getstate()
    registry = dict(orch._REGISTRY)

    def forbidden(*args, **kwargs):
        raise AssertionError("query performed execution or drew RNG")

    monkeypatch.setattr(orch, "_submit_live_intent", forbidden)
    monkeypatch.setattr(orch, "_emit", forbidden)
    monkeypatch.setattr(random.Random, "randint", forbidden)
    monkeypatch.setattr(RNGState, "restore", forbidden)
    result = query_action_availability(query, loader=loader)
    assert result.status == "available"
    assert result == query_action_availability(query, loader=loader)
    assert query == before
    assert live.rng.getstate() == rng
    assert registry == orch._REGISTRY
    assert not set(type(result).model_fields) & {
        "command_id",
        "state_delta",
        "proposed_events",
        "rng_transition",
        "receipt",
    }
    assert ActionAvailabilityRequest.model_validate_json(query.model_dump_json()) == query
    assert ActionAvailabilityResult.model_validate_json(result.model_dump_json()) == result


def test_old_snapshot_available_does_not_authorize_new_state():
    request, _, _, loader = npc_case()
    old = query_for(request)
    assert query_action_availability(old, loader=loader).status == "available"
    newer = deepcopy(request)
    newer.state_snapshot.__dict__["world_version"] = 8
    newer.state_snapshot.character_states[1].__dict__.update(
        action_available=False, attacks_remaining=0
    )
    query = query_action_availability(query_for(newer), loader=loader)
    assert query.snapshot_world_version == 8
    assert query.status == "unavailable"
    assert execute(newer, loader).status == "rejected"
    assert query_action_availability(old, loader=loader).snapshot_world_version == 7


def test_availability_unknown_choice_and_strict_schema():
    request, _, _ = request_and_live()
    request.payload.weapon_id = None
    query = query_for(request)
    result = query_action_availability(query, loader=synthetic_loader())
    assert result.status == "unknown"
    assert result.reason.code == "attack.choice_required"
    for key in ("command_id", "rng_context", "unknown"):
        raw = query.model_dump(mode="json") | {key: "forbidden"}
        with pytest.raises(ValidationError):
            ActionAvailabilityRequest.model_validate_json(json.dumps(raw))
    for field in type(query).model_fields:
        raw = query.model_dump(mode="json")
        if field not in raw:
            continue  # Version-specific optional fields are absent from this wire shape.
        del raw[field]
        with pytest.raises(ValidationError):
            ActionAvailabilityRequest.model_validate_json(json.dumps(raw))
    for action_id in ("", 23, False):
        with pytest.raises(ValidationError):
            CombatIntentPayload(intent_type="attack", stat_block_action_id=action_id)


def test_missing_weapon_does_not_offer_unsupported_choices(monkeypatch):
    request, _, _ = request_and_live()
    request.payload.weapon_id = None
    loader = synthetic_loader()
    from dnd5e_srd_data.schema.item import WeaponProperty

    loader.get_weapon(WEAPON).properties = {WeaponProperty.LIGHT}
    request = request.model_copy(update={"ruleset_binding": ruleset_binding(loader)})

    def forbidden(*args, **kwargs):
        raise AssertionError("execution RNG restored")

    monkeypatch.setattr(RNGState, "restore", forbidden)
    result = execute(request, loader)
    available = query_action_availability(query_for(request), loader=loader)
    assert result.status == "unsupported"
    assert result.choice is None
    assert result.error.code == "weapon.capability"
    assert result.state_delta is None
    assert result.rng_transition is None
    assert result.proposed_events == ()
    assert available.status == "unknown"
    assert available.reason.code == result.error.code


def test_host_xp_and_template_closure_is_required():
    request, _, _, _ = npc_case()
    for field in ("xp_value_by_entity", "monster_slug_by_entity"):
        raw = request.model_dump(mode="json")
        raw["state_snapshot"]["combat_state"][field] = {
            "absent": 175 if field.startswith("xp") else NPC_TEMPLATE
        }
        with pytest.raises(ValidationError):
            RuleEvaluationRequest.model_validate_json(json.dumps(raw))


@pytest.mark.parametrize("component", ["bonus", "damage", "range", "kind", "multiple", "duplicate"])
def test_unknown_npc_mechanics_fail_closed_before_rng_restore(monkeypatch, component):
    request, _, _, loader = npc_case()
    action = loader.get_monster(NPC_TEMPLATE).actions[0]
    activity = action.activities[0]
    if component == "bonus":
        action.activities[0] = activity.model_copy(
            update={"attack": activity.attack.model_copy(update={"bonus": "--7"})}
        )
    elif component == "damage":
        activity.damage.parts[0] = activity.damage.parts[0].model_copy(update={"bonus": "--3"})
    elif component == "range":
        action.activities[0] = activity.model_copy(
            update={"range": activity.range.model_copy(update={"value": "unbounded"})}
        )
    elif component == "kind":
        action.kind = MonsterActionKind.BONUS_ACTION
    elif component == "multiple":
        action.activities.append(deepcopy(activity))
    else:
        loader.get_monster(NPC_TEMPLATE).actions.append(deepcopy(action))
    request = request.model_copy(update={"ruleset_binding": ruleset_binding(loader)})
    monkeypatch.setattr(
        RNGState, "restore", lambda self: pytest.fail("restored RNG for unsupported mechanics")
    )
    assert execute(request, loader).status == "unsupported"
    assert query_action_availability(query_for(request), loader=loader).status == "unknown"


def test_entry_revalidates_mutated_typed_actor_identity_as_schema_error():
    request, _, _, loader = npc_case()
    query = query_for(request)
    request.payload.source_id = HERO
    query.payload.source_id = HERO
    with pytest.raises(ValidationError):
        execute(request, loader)
    with pytest.raises(ValidationError):
        query_action_availability(query, loader=loader)


@pytest.mark.parametrize("action_id", ["scimitar", "light-crossbow"])
def test_canonical_bandit_explicit_attack_cost_turn_events_and_rng(action_id):
    """Compare full results with Legacy and apply the SRD Scimitar correction."""
    seed = 0
    request, handle, live, _ = npc_case(seed=seed)
    loader = BundledAssetLoader()
    monster = loader.get_monster("bandit")
    live.ruleset_loader = loader
    live.monster_slug_by_entity[FOE] = "bandit"
    scores = monster.ability_scores
    live.initiative[1] = live.initiative[1].model_copy(
        update={
            "strength": scores.str,
            "dexterity": scores.dex,
            "constitution": scores.con,
            "intelligence": scores.int,
            "wisdom": scores.wis,
            "charisma": scores.cha,
            "proficiency_bonus_override": monster.proficiency_bonus,
        }
    )
    request = request.model_copy(
        update={
            "payload": CombatIntentPayload(
                intent_type="attack", source_id=FOE, stat_block_action_id=action_id, target_id=HERO
            ),
            "state_snapshot": capture_combat_snapshot(
                live,
                resource_state=None,
                casting_state=None,
                inventory_state=InventoryState(entries=()),
                grid=GridScene(width=3, height=3),
                world_version=7,
                combat_id="combat:synthetic",
            ),
            "ruleset_binding": ruleset_binding(loader),
        }
    )
    if action_id == "light-crossbow":
        request = request.model_copy(
            update={
                "creature_sight_facts": (
                    CreatureSightFact(
                        need=CreatureSightNeed(observer_id=HERO, source_id=FOE), visible=True
                    ),
                )
            }
        )
    assert query_action_availability(query_for(request), loader=loader).status == "available"
    asyncio.run(orch.submit_player_intent(handle, FOE, request.payload))
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    attacked = apply_delta(request.state_snapshot, result)
    before = request.state_snapshot.combat_state
    combat = attacked.combat_state
    assert (combat.current_turn_index, combat.round_number, combat.turn_serial) == (
        before.current_turn_index,
        before.round_number,
        before.turn_serial,
    )
    attacker = next(actor for actor in attacked.character_states if actor.entity_id == FOE)
    assert not attacker.action_available
    assert attacker.action_taken_this_turn
    assert attacker.attack_rolls_made_this_turn == 1
    assert attacker.bonus_action_available
    assert attacker.reaction_available
    passed, events = pass_after_attack(request, result, attacked, loader)
    assert not passed.rng_transition.state_changed
    expected_events = list(live.event_log)
    expected_rng = RNGState.capture(live.rng)
    expected_after = capture_combat_snapshot(
        live,
        resource_state=None,
        casting_state=None,
        inventory_state=InventoryState(entries=()),
        grid=GridScene(width=3, height=3),
        world_version=7,
        combat_id="combat:synthetic",
    )
    if action_id == "scimitar":
        # SRD 5.2.1 p. 261: +3 to hit and 1d6 + 1 slashing.
        # The fixed seed hits with both the SRD and Legacy modifiers.
        dice = random.Random(seed)
        natural = dice.randint(1, 20)
        damage = dice.randint(1, 6) + 1
        expected_rng = RNGState.capture(dice)
        for index, event in enumerate(expected_events):
            if isinstance(event, AttackRolled):
                expected_events[index] = event.model_copy(
                    update={"natural": natural, "modifier": 3, "roll_total": natural + 3}
                )
            elif isinstance(event, DamageApplied):
                expected_events[index] = event.model_copy(
                    update={"amount": damage, "damage_type": "slashing"}
                )
        hero_before = next(
            actor for actor in request.state_snapshot.character_states if actor.entity_id == HERO
        )
        hero_attacked = next(
            actor for actor in attacked.character_states if actor.entity_id == HERO
        )
        assert hero_attacked.hp_current == hero_before.hp_current - damage
        expected_after = expected_after.model_copy(
            update={
                "character_states": tuple(
                    actor.model_copy(update={"hp_current": hero_before.hp_current - damage})
                    if actor.entity_id == HERO
                    else actor
                    for actor in expected_after.character_states
                )
            }
        )
    assert events == with_round_ends(expected_events)
    assert result.rng_transition.next_state == passed.rng_transition.next_state == expected_rng
    assert apply_delta(attacked, passed) == expected_after


@pytest.mark.parametrize("adjacent", [True, False])
@pytest.mark.parametrize("action_id", ["light-crossbow", "scimitar"])
def test_stateless_bandit_attack_checks_separate_hostile(adjacent, action_id):
    """The nearby enemy can differ from the attack's fixed target."""
    request, _, _, _ = npc_case()
    loader = BundledAssetLoader()
    wire = request.model_dump(mode="json")
    wire["payload"] = CombatIntentPayload(
        intent_type="attack", source_id=FOE, stat_block_action_id=action_id, target_id=HERO
    ).model_dump(mode="json")
    wire["ruleset_binding"] = ruleset_binding(loader).model_dump(mode="json")
    snapshot = wire["state_snapshot"]
    nearby = "char:nearby"
    combat = snapshot["combat_state"]
    combat["monster_slug_by_entity"][FOE] = "bandit"
    combat["actor_zone"].update(
        {
            FOE: "0,0",
            HERO: "2,0" if action_id == "light-crossbow" else "1,0",
            nearby: ("1,0" if action_id == "light-crossbow" else "0,1") if adjacent else "2,2",
        }
    )
    combat["party_ids"].append(nearby)
    combat["initiative_ids"].append(nearby)
    combat["movement_ledgers"][nearby] = deepcopy(combat["movement_ledgers"][HERO])
    other = deepcopy(snapshot["character_states"][0])
    other.update(entity_id=nearby, name="Nearby hero", initiative=0)
    snapshot["character_states"].append(other)
    request = RuleEvaluationRequest.model_validate_json(json.dumps(wire))
    if adjacent and action_id == "light-crossbow":
        request = request.model_copy(
            update={
                "creature_sight_facts": (
                    CreatureSightFact(
                        need=CreatureSightNeed(observer_id=nearby, source_id=FOE), visible=True
                    ),
                )
            }
        )
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    rolls = [e for e in result.proposed_events if isinstance(e, AttackRolled)]
    assert len(rolls) == 1
    assert rolls[0].advantage == (
        "disadvantage" if adjacent and action_id == "light-crossbow" else "normal"
    )
    assert ("ranged_in_melee" in rolls[0].disadvantage_sources) == (
        adjacent and action_id == "light-crossbow"
    )
    assert execute(request, loader) == result


@pytest.mark.parametrize("visible", [False, None])
def test_stateless_ranged_attack_distinguishes_hidden_and_missing_adjacent_sight(visible):
    """A known hidden neighbor does not penalize; an unknown pair stops before RNG."""
    request, _, _, _ = npc_case()
    loader = BundledAssetLoader()
    wire = request.model_dump(mode="json")
    wire["payload"] = CombatIntentPayload(
        intent_type="attack", source_id=FOE, stat_block_action_id="light-crossbow", target_id=HERO
    ).model_dump(mode="json")
    wire["ruleset_binding"] = ruleset_binding(loader).model_dump(mode="json")
    combat = wire["state_snapshot"]["combat_state"]
    combat["monster_slug_by_entity"][FOE] = "bandit"
    combat["actor_zone"].update({FOE: "0,0", HERO: "2,0", "char:nearby": "1,0"})
    combat["party_ids"].append("char:nearby")
    combat["initiative_ids"].append("char:nearby")
    combat["movement_ledgers"]["char:nearby"] = deepcopy(combat["movement_ledgers"][HERO])
    near = deepcopy(wire["state_snapshot"]["character_states"][0])
    near.update(entity_id="char:nearby", name="Nearby hero", initiative=0)
    wire["state_snapshot"]["character_states"].append(near)
    request = RuleEvaluationRequest.model_validate_json(json.dumps(wire))
    if visible is False:
        request = request.model_copy(
            update={
                "creature_sight_facts": (
                    CreatureSightFact(
                        need=CreatureSightNeed(observer_id="char:nearby", source_id=FOE),
                        visible=False,
                    ),
                )
            }
        )
    result = execute(request, loader)
    if visible is None:
        assert result.status == "unsupported"
        assert result.error.code == "attack.sight"
        assert result.state_delta is None
        assert result.rng_transition is None
        assert result.proposed_events == ()
    else:
        assert result.status == "accepted", result.error
        (roll,) = [event for event in result.proposed_events if isinstance(event, AttackRolled)]
        assert roll.advantage == "normal"
        assert "ranged_in_melee" not in roll.disadvantage_sources
    assert query_action_availability(query_for(request), loader=loader).status == "available"
