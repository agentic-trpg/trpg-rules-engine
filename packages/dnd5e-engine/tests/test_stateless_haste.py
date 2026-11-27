"""Public stateless Haste cast, paired follow-up, and exact target end boundaries."""

import asyncio
import json
from copy import deepcopy

import pytest
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader

from dnd5e_engine.action_policy import grant_group
from dnd5e_engine.evaluation import evaluate_attack_with_gate
from dnd5e_engine.evaluation_attack import attack_fact_needs
from dnd5e_engine.evaluation_availability import (
    ActionAvailabilityRequest,
    query_action_availability,
)
from dnd5e_engine.evaluation_casting import CastingStateV20, SpellMaterial, SpellSelection
from dnd5e_engine.evaluation_check_facts import CreatureSightFact
from dnd5e_engine.evaluation_contracts import (
    SCHEMA_VERSION,
    CombatIntentPayload,
    RuleEvaluationRequest,
    RuleEvaluationResult,
)
from dnd5e_engine.evaluation_delta import (
    ActionBudgetUpdate,
    ConcentrationUpdate,
    ConditionsUpdate,
    EffectLifecycleUpdate,
)
from dnd5e_engine.evaluation_haste_delta import EffectFollowUpCreate, HasteGraphCreate
from dnd5e_engine.evaluation_rng import RNGState
from dnd5e_engine.evaluation_ruleset import ruleset_binding
from dnd5e_engine.evaluation_state import CombatSnapshot
from dnd5e_engine.events import AttackMissedPosition, AttackRolled
from tests.evaluation_support import FOE, HERO
from tests.test_stateless_attack import execute, next_request
from tests.test_stateless_attack_concentration import ATTACKER
from tests.test_stateless_hold_cast import apply_existing, cast_case
from tests.test_stateless_spell_feature import apply_healing


def haste_case(*, target=FOE, willing=True, immune=False):
    """Build the reviewed caster, source and optional condition-immunity case."""
    request, _, _, loader = cast_case()
    canonical = BundledAssetLoader()
    loader = MemoryAssetLoader(
        items=[loader.get_item(s) for s in loader.list_slugs("items")],
        spells=[loader.get_spell(s) for s in loader.list_slugs("spells")]
        + [canonical.get_spell("haste")],
        classes=[loader.get_class(s) for s in loader.list_slugs("classes")],
        subclasses=[loader.get_subclass(s) for s in loader.list_slugs("subclasses")],
        features=[loader.get_feature(s) for s in loader.list_slugs("features")],
        conditions=[canonical.get_condition("incapacitated"), canonical.get_condition("paralyzed")],
    )
    snapshot = request.state_snapshot
    old = snapshot.casting_state.actors[0].sources[0]
    spells = [
        SpellSelection(
            spell_id="haste" if s == "hold-person" else s,
            prepared_order=old.prepared_spells.index(s) if s in old.prepared_spells else None,
            material=SpellMaterial(inventory_instance_id="pouch:wizard", available=True)
            if s == "hold-person"
            else None,
        )
        for s in old.known_spells
    ]
    cast = CastingStateV20.model_validate(
        {
            "actors": (
                {
                    "actor_id": FOE,
                    "verbal_available": True,
                    "sources": (
                        {
                            "source_id": "class:wizard",
                            "class_slug": "wizard",
                            "ability": "int",
                            "spells": tuple(spells),
                        },
                    ),
                },
            )
        }
    )
    wire = json.loads(request.model_dump_json())
    wire["schema_version"] = SCHEMA_VERSION
    wire["ruleset_binding"] = ruleset_binding(loader).model_dump(mode="json")
    wire["payload"] = CombatIntentPayload(
        intent_type="cast_spell",
        spell_id="haste",
        spell_source_id="class:wizard",
        target_id=target,
        willing_target_ids=(target,) if willing else (),
        slot_level=3,
    ).model_dump(mode="json")
    wire_snapshot = wire["state_snapshot"]
    wire_snapshot["snapshot_schema_version"] = "engine-snapshot/20"
    wire_snapshot["casting_state"] = cast.model_dump(mode="json")
    for actor in wire_snapshot["character_states"]:
        actor.pop("spells_known")
        if actor["weapon_in_hands"]:
            instance = f"inventory:held:{actor['entity_id']}"
            actor["held_weapon_instance_id"] = instance
            wire_snapshot["inventory_state"]["entries"].append(
                {
                    "instance_id": instance,
                    "owner_id": actor["entity_id"],
                    "item_slug": actor["weapon_in_hands"],
                    "quantity": 1,
                    "charges_remaining_per_unit": 0,
                    "accessible": True,
                }
            )
        if immune and actor["entity_id"] == target:
            actor["condition_immunities"] = ["incapacitated"]
    return RuleEvaluationRequest.model_validate_json(json.dumps(wire)), loader


def apply_haste(snapshot, result):
    """Apply the typed graph change in the test consumer before the next public call."""
    graph = next(
        (
            o
            for o in result.state_delta.operations
            if isinstance(o, (HasteGraphCreate, EffectFollowUpCreate))
        ),
        None,
    )
    if graph is None:
        return apply_existing(snapshot, result)
    same_pass_expiry = next(
        (
            o
            for o in result.state_delta.operations
            if isinstance(graph, EffectFollowUpCreate)
            and isinstance(o, EffectLifecycleUpdate)
            and o.identity == graph.lifecycle.identity
        ),
        None,
    )
    if same_pass_expiry is not None:
        assert same_pass_expiry.expected_effect == graph.effect
        assert same_pass_expiry.expected_lifecycle == graph.lifecycle
        assert same_pass_expiry.expected_lineage == graph.lineage
        assert (
            same_pass_expiry.effect
            is same_pass_expiry.lifecycle
            is same_pass_expiry.lineage
            is None
        )
        assert result.state_delta.operations.index(graph) < result.state_delta.operations.index(
            same_pass_expiry
        )
    filtered = result.model_copy(
        update={
            "state_delta": result.state_delta.model_copy(
                update={
                    "operations": tuple(
                        o
                        for o in result.state_delta.operations
                        if o is not graph and o is not same_pass_expiry
                    )
                }
            )
        }
    )
    initial = isinstance(graph, HasteGraphCreate)
    after = (apply_healing if initial else apply_existing)(snapshot, filtered)
    if same_pass_expiry is not None:
        return after
    state = after.combat_state
    updates = {
        "effect_lifecycles": (*state.effect_lifecycles, graph.lifecycle),
        "conditions_by_effect": (*state.conditions_by_effect, graph.lineage),
    }
    actors = after.character_states
    if initial:
        updates.update(
            concentration_chain={graph.source_id: list(graph.chain)},
            concentration_rounds_remaining={graph.source_id: graph.rounds},
        )
        actors = tuple(
            a.model_copy(update={"concentration_effect_id": graph.concentration_id})
            if a.entity_id == graph.source_id
            else a
            for a in actors
        )
    return CombatSnapshot.model_validate_json(
        after.model_copy(
            update={
                "effect_states": (*after.effect_states, graph.effect),
                "character_states": actors,
                "combat_state": state.model_copy(update=updates),
            }
        ).model_dump_json()
    )


def step(request, loader, *, actor_id=None, drop=False):
    """Exercise public evaluation and round-trip the accepted result, leaving inputs fixed."""
    if actor_id:
        request = request.model_copy(
            update={
                "actor_id": actor_id,
                "payload": CombatIntentPayload(
                    intent_type="drop_concentration" if drop else "pass"
                ),
            }
        )
    original = deepcopy(request)
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    assert request == original
    result = RuleEvaluationResult.model_validate_json(result.model_dump_json())
    assert result.rng_transition.state_changed is False
    return request.model_copy(
        update={"state_snapshot": apply_haste(request.state_snapshot, result)}
    ), result


def current(request):
    state = request.state_snapshot.combat_state
    return state.initiative_ids[state.current_turn_index]


@pytest.fixture
def hasted_position_attack():
    """Cast Haste publicly, then pass to the granted actor's turn."""
    request, loader = haste_case(target=HERO)
    request, _ = step(request, loader)
    for _ in request.state_snapshot.combat_state.initiative_ids:
        if current(request) == HERO:
            break
        request, _ = step(request, loader, actor_id=current(request))
    assert current(request) == HERO
    snapshot = request.state_snapshot
    [effect] = snapshot.effect_states
    actor = next(a for a in snapshot.character_states if a.entity_id == HERO)
    request = RuleEvaluationRequest.model_validate(
        request.model_copy(
            update={
                "schema_version": "engine-evaluation/49",
                "command_id": "command:hasted-aim",
                "actor_id": HERO,
                "payload": CombatIntentPayload(
                    intent_type="attack",
                    weapon_instance_id=actor.held_weapon_instance_id,
                    target_cell="1,1",
                    action_grant=(effect.id, effect.origin),
                ),
                "faerie_fire_visual_facts": (),
            }
        )
    )
    return request, loader


def _with_attack_sight(request, loader):
    """Supply the public preflight's exact directed sight dependencies."""
    return request.model_copy(
        update={
            "creature_sight_facts": tuple(
                CreatureSightFact(need=need, visible=True)
                for need in attack_fact_needs(request, loader)
            )
        }
    )


@pytest.mark.parametrize("ordinary_first", [False, True])
@pytest.mark.parametrize("occupied", [False, True])
def test_haste_funds_position_attack_independently(
    hasted_position_attack, ordinary_first, occupied
):
    """Charge the bound grant and count one roll for either kind of position attack."""
    request, loader = hasted_position_attack
    if ordinary_first:
        ordinary = _with_attack_sight(
            request.model_copy(
                update={"payload": request.payload.model_copy(update={"action_grant": None})}
            ),
            loader,
        )
        paid = execute(ordinary, loader)
        assert paid.status == "accepted", paid.error
        assert any(isinstance(event, AttackMissedPosition) for event in paid.proposed_events)
        request = next_request(
            ordinary,
            paid,
            apply_haste(ordinary.state_snapshot, paid),
            command_id="command:hasted-aim-after-ordinary",
            payload=request.payload,
        )
    snapshot = request.state_snapshot
    occupied_payload = request.payload.model_copy(
        update={"target_cell": snapshot.combat_state.actor_zone[FOE]}
    )
    position_query = ActionAvailabilityRequest(
        schema_version="engine-availability/18",
        session_id=request.session_id,
        operation_kind="combat.intent",
        actor_id=HERO,
        payload=request.payload,
        state_snapshot=snapshot,
        ruleset_binding=request.ruleset_binding,
        include_hit_preview=True,
    )
    available = query_action_availability(position_query, loader=loader)
    assert available.status == "available", available.reason
    assert available.hit_preview.status == "unknown"
    assert (
        query_action_availability(
            position_query.model_copy(update={"payload": occupied_payload}), loader=loader
        )
        == available
    )

    if occupied:
        request = request.model_copy(update={"payload": occupied_payload})
    request = _with_attack_sight(request, loader)
    before = deepcopy(request)
    outcome = asyncio.run(evaluate_attack_with_gate(request, loader=loader))
    assert isinstance(outcome, tuple)
    evaluated, result = outcome
    assert result.status == "accepted", result.error
    assert request == evaluated == before
    result = RuleEvaluationResult.model_validate_json(result.model_dump_json())
    result.verify_request(request)
    assert result.rng_transition.state_changed
    [budget] = [op for op in result.state_delta.operations if isinstance(op, ActionBudgetUpdate)]
    [effect] = snapshot.effect_states
    assert budget.actor_id == HERO
    assert budget.expected.action_available is (not ordinary_first)
    assert budget.value == budget.expected.model_copy(
        update={
            "action_grants_spent": ((effect.id, effect.origin),),
            "action_grant_groups_spent": (grant_group(effect),),
            "action_taken_this_turn": True,
            "attack_rolls_made_this_turn": budget.expected.attack_rolls_made_this_turn + 1,
        }
    )
    if occupied:
        [roll] = [event for event in result.proposed_events if isinstance(event, AttackRolled)]
        assert roll.target_id == FOE
    else:
        declaration, miss = result.proposed_events
        assert declaration.target_id is None
        assert isinstance(miss, AttackMissedPosition)
        assert miss.target_cell == request.payload.target_cell
        assert result.state_delta.operations == (budget,)
        assert result.stage_facts.coverage == "uncovered"
        assert miss.advantage == "disadvantage"
        rng = request.rng_context.state.restore()
        assert miss.roll_detail.d20.faces == [rng.randint(1, 20) for _ in range(2)]
        assert result.rng_transition.next_state == RNGState.capture(rng)

    spent = next_request(
        request,
        result,
        apply_haste(snapshot, result),
        command_id="command:hasted-aim-spent",
        payload=request.payload,
    )
    rejected = execute(spent, loader)
    assert rejected.status == "rejected"
    assert rejected.error.code == "action_restricted"
    assert rejected.proposed_events == ()
    assert rejected.state_delta is rejected.rng_transition is None


@pytest.mark.parametrize(
    "changes, error_code",
    [
        ({"target_cell": "3,1"}, "target_cell_invalid"),
        ({"action_grant": ("effect:hasted", "forged-origin")}, "action_restricted"),
    ],
)
def test_invalid_haste_aim_has_no_payment_or_roll(
    hasted_position_attack, changes, error_code, monkeypatch
):
    """Refuse invalid geometry or a forged grant before proposing any mutation."""
    request, loader = hasted_position_attack
    request = request.model_copy(update={"payload": request.payload.model_copy(update=changes)})
    monkeypatch.setattr(
        RNGState, "restore", lambda self: pytest.fail("invalid aim restored its RNG")
    )
    result = execute(request, loader)
    assert result.status == "rejected"
    assert result.error.code == error_code
    assert result.proposed_events == ()
    assert result.state_delta is result.rng_transition is None


@pytest.mark.parametrize("ending", ["duration", "drop"])
def test_self_haste_follow_up_survives_current_turn_and_expires_at_next_target_end(ending):
    request, loader = haste_case()
    request, cast = step(request, loader)
    [created] = [o for o in cast.state_delta.operations if isinstance(o, HasteGraphCreate)]
    assert created.rounds == 10
    child = created.effect.end_effects[0]
    while current(request) != FOE:
        request, _ = step(request, loader, actor_id=current(request))
    if ending == "duration":
        while request.state_snapshot.effect_states == (created.effect,):
            request, ended = step(request, loader, actor_id=current(request))
    else:
        request, ended = step(request, loader, actor_id=FOE, drop=True)
        request, same_turn = step(request, loader, actor_id=FOE)
        assert not any(
            isinstance(o, EffectLifecycleUpdate) for o in same_turn.state_delta.operations
        )
    removal = next(o for o in ended.state_delta.operations if isinstance(o, EffectLifecycleUpdate))
    follow_up = next(o for o in ended.state_delta.operations if isinstance(o, EffectFollowUpCreate))
    assert removal.effect is None
    assert (
        next(
            o for o in ended.state_delta.operations if isinstance(o, ConcentrationUpdate)
        ).effect_id
        is None
    )
    assert child == follow_up.effect
    assert follow_up.ended_identity == removal.identity
    events = [e.type for e in ended.proposed_events]
    i = events.index("effect_expired")
    assert events[i : i + 3] == ["effect_expired", "effect_applied", "condition_applied"]
    if ending == "drop":
        assert request.state_snapshot.effect_states == (child,)
        for _ in range(3):
            request, advanced = step(request, loader, actor_id=current(request))
            if not request.state_snapshot.effect_states:
                expired = advanced
                break
        else:
            pytest.fail("the child's target never completed its applicable end")
    else:
        # The parent ends on the caster's turn. The other actors may have their
        # turns before the target returns, so stop at the actual later expiry.
        expired = ended
        for _ in range(3):
            if not request.state_snapshot.effect_states:
                break
            request, expired = step(request, loader, actor_id=current(request))
        else:
            pytest.fail("the child's target never completed its applicable end")
    assert not request.state_snapshot.effect_states
    expiry_events = [e for e in expired.proposed_events if e.type == "effect_expired"]
    assert [e.effect_id for e in expiry_events].count(child.id) == 1
    lifecycle_ops = [
        o for o in expired.state_delta.operations if isinstance(o, EffectLifecycleUpdate)
    ]
    assert [o.identity for o in lifecycle_ops].count(follow_up.lifecycle.identity) == 1


def test_duration_follow_up_expires_at_later_target_end_in_same_pass():
    """A new Lethargy enters a later phase and expires on the skipped target's actual turn."""
    request, loader = haste_case(target=ATTACKER)
    request, cast = step(request, loader)
    (created,) = (o for o in cast.state_delta.operations if isinstance(o, HasteGraphCreate))
    turns_per_round = len(request.state_snapshot.combat_state.initiative_ids)
    for _ in range(turns_per_round * created.rounds):
        if current(request) == FOE and (
            request.state_snapshot.combat_state.concentration_rounds_remaining[FOE] == 1
        ):
            break
        request, _ = step(request, loader, actor_id=current(request))
    else:
        pytest.fail("the caster never reached the last concentration Turn")

    previous = request.state_snapshot.combat_state
    request, ended = step(request, loader, actor_id=FOE)
    graph = tuple(
        op
        for op in ended.state_delta.operations
        if isinstance(op, (EffectLifecycleUpdate, EffectFollowUpCreate))
    )
    parent_end, child, child_end = graph
    assert isinstance(parent_end, EffectLifecycleUpdate)
    assert isinstance(child, EffectFollowUpCreate)
    assert isinstance(child_end, EffectLifecycleUpdate)
    assert parent_end.identity == child.ended_identity == created.lifecycle.identity
    assert child_end.identity == child.lifecycle.identity
    assert child_end.expected_effect == child.effect == created.effect.end_effects[0]
    assert child_end.expected_lifecycle == child.lifecycle
    assert child_end.expected_lineage == child.lineage
    assert not any(isinstance(op, ConditionsUpdate) for op in ended.state_delta.operations)
    events = ended.proposed_events
    assert [
        (event.actor_id, event.phase)
        for event in events
        if event.type == "turn_phase" and event.actor_id
    ] == [(FOE, "turn_end"), (ATTACKER, "turn_start"), (ATTACKER, "turn_end"), (HERO, "turn_start")]
    end_index = next(
        i
        for i, event in enumerate(events)
        if event.type == "turn_phase" and event.actor_id == ATTACKER and event.phase == "turn_end"
    )
    assert [event.type for event in events[end_index + 1 : end_index + 4]] == [
        "effect_expired",
        "condition_removed",
        "turn_ended",
    ]
    assert events[end_index + 1].origin == child.effect.origin
    assert events[end_index + 2].condition == "incapacitated"
    after = request.state_snapshot
    assert current(request) == HERO
    assert after.combat_state.turn_serial == previous.turn_serial + 2
    assert not after.effect_states
    assert not after.combat_state.effect_lifecycles
    assert not after.combat_state.conditions_by_effect
    assert all(not actor.conditions for actor in after.character_states)


def test_willing_target_and_immunity_are_resolved_before_and_after_haste():
    rejected, loader = haste_case(willing=False)
    result = execute(rejected, loader)
    assert result.status == "rejected"
    assert result.state_delta is None
    request, loader = haste_case(target=HERO, immune=True)
    request, _ = step(request, loader)
    request, ended = step(request, loader, actor_id=FOE, drop=True)
    follow_up = next(o for o in ended.state_delta.operations if isinstance(o, EffectFollowUpCreate))
    assert follow_up.lineage.statuses == []
    assert follow_up.effect.statuses == {"incapacitated"}
    assert not any(e.type == "condition_applied" for e in ended.proposed_events)
    target = next(a for a in request.state_snapshot.character_states if a.entity_id == HERO)
    assert target.movement_remaining == 0
