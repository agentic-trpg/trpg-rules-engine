"""Position aim uses the real query and submit APIs without inventing an occupant."""

import asyncio
import json
import random

import pytest
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader

from dnd5e_engine.activities.effects import passive_effect_to_active_effect
from dnd5e_engine.evaluation import evaluate, evaluate_attack_with_gate
from dnd5e_engine.evaluation_actor import combatant
from dnd5e_engine.evaluation_attack import attack_fact_needs
from dnd5e_engine.evaluation_availability import (
    ActionAvailabilityRequest,
    query_action_availability,
)
from dnd5e_engine.evaluation_check_facts import CreatureSightFact
from dnd5e_engine.evaluation_contracts import CombatIntentPayload, RuleEvaluationRequest
from dnd5e_engine.evaluation_effects import EffectState, effect_state
from dnd5e_engine.evaluation_pre_attack import sanctuary_application
from dnd5e_engine.evaluation_preflight import prepare_attack
from dnd5e_engine.evaluation_state import CombatSnapshot
from dnd5e_engine.events import AttackMissedPosition, AttackRolled, DamageApplied, Death
from dnd5e_engine.spatial import parse_cell
from tests.evaluation_support import FOE, HERO, WEAPON, synthetic_loader
from tests.test_hit_preview import _current_attack
from tests.test_stateless_haste import hasted_position_attack


def test_empty_adjacent_aim_spends_attack_without_roll_or_target() -> None:
    """A legal empty cell accepts an attack and never fabricates a combatant identity."""
    base, loader = _current_attack()
    state = base.state_snapshot.combat_state
    x, y = parse_cell(state.actor_zone[base.actor_id])
    occupied = set(state.actor_zone.values())
    grid = base.state_snapshot.scene_state.grid
    cell = next(
        f"{x + dx},{y + dy}"
        for dx, dy in ((1, 0), (0, 1), (1, 1), (-1, 0), (0, -1))
        if 0 <= x + dx < grid.width
        and 0 <= y + dy < grid.height
        and f"{x + dx},{y + dy}" not in occupied
    )
    request = RuleEvaluationRequest.model_validate(
        base.model_copy(
            update={
                "schema_version": "engine-evaluation/49",
                "payload": base.payload.model_copy(update={"target_id": None, "target_cell": cell}),
            }
        )
    )
    query = ActionAvailabilityRequest(
        schema_version="engine-availability/18",
        session_id=request.session_id,
        operation_kind="combat.intent",
        actor_id=request.actor_id,
        payload=request.payload,
        state_snapshot=request.state_snapshot,
        ruleset_binding=request.ruleset_binding,
        include_hit_preview=True,
    )
    available = query_action_availability(query, loader=loader)
    assert available.status == "available"
    assert available.hit_preview is not None
    assert available.hit_preview.status == "unknown"
    occupied_query = query.model_copy(
        update={"payload": query.payload.model_copy(update={"target_cell": state.actor_zone[FOE]})}
    )
    assert query_action_availability(occupied_query, loader=loader) == available
    needs = attack_fact_needs(request, loader)
    request = request.model_copy(
        update={
            "creature_sight_facts": tuple(
                CreatureSightFact(need=need, visible=True) for need in needs
            )
        }
    )
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "accepted", result.error
    assert result.rng_transition is not None
    assert not result.rng_transition.state_changed
    misses = [event for event in result.proposed_events if isinstance(event, AttackMissedPosition)]
    assert len(misses) == 1
    assert misses[0].roll_detail is None
    assert not any(isinstance(event, AttackRolled) for event in result.proposed_events)
    assert all(getattr(event, "target_id", None) is None for event in result.proposed_events)


@pytest.mark.parametrize("with_grant", [False, True])
def test_unrelated_sanctuary_keeps_empty_aim_and_invalid_cell_rules(
    with_grant: bool,
) -> None:
    """A ward on a different creature cannot turn a position aim into a save."""
    from dnd5e_engine.evaluation import PendingPreAttackChoice
    from dnd5e_engine.evaluation_ruleset import ruleset_binding
    from dnd5e_engine.events import SaveRolled
    from tests.test_stateless_haste import _with_attack_sight

    request, original = hasted_position_attack.__wrapped__()
    loader = MemoryAssetLoader(
        items=[original.get_item(slug) for slug in original.list_slugs("items")],
        spells=[
            *(original.get_spell(slug) for slug in original.list_slugs("spells")),
            BundledAssetLoader().get_spell("sanctuary"),
        ],
        classes=[original.get_class(slug) for slug in original.list_slugs("classes")],
        subclasses=[original.get_subclass(slug) for slug in original.list_slugs("subclasses")],
        features=[original.get_feature(slug) for slug in original.list_slugs("features")],
        conditions=[original.get_condition(slug) for slug in original.list_slugs("conditions")],
    )
    snapshot = request.state_snapshot
    target = next(actor for actor in snapshot.character_states if actor.entity_id == FOE)
    ward = sanctuary_application(combatant(target), FOE, "wis", loader)
    payload = (
        request.payload if with_grant else request.payload.model_copy(update={"action_grant": None})
    )
    request = _with_attack_sight(
        request.model_copy(
            update={
                "payload": payload,
                "state_snapshot": snapshot.model_copy(
                    update={"effect_states": (*snapshot.effect_states, ward)}
                ),
                "ruleset_binding": ruleset_binding(loader),
            }
        ),
        loader,
    )
    plain = asyncio.run(evaluate(request, loader=loader))
    same_request, gated = asyncio.run(evaluate_attack_with_gate(request, loader=loader))
    assert same_request == request
    assert gated == plain
    assert gated.status == "accepted", gated.error
    assert any(isinstance(event, AttackMissedPosition) for event in gated.proposed_events)

    outside = request.model_copy(
        update={"payload": request.payload.model_copy(update={"target_cell": "99,99"})}
    )
    same_outside, refused = asyncio.run(evaluate_attack_with_gate(outside, loader=loader))
    assert same_outside == outside
    assert refused.status != "accepted"
    assert refused.rng_transition is None
    if with_grant:
        forged_grant = request.model_copy(
            update={
                "payload": request.payload.model_copy(
                    update={"action_grant": ("effect:hasted", "cast:forged")}
                )
            }
        )
        _, forged = asyncio.run(evaluate_attack_with_gate(forged_grant, loader=loader))
        assert forged.status != "accepted"
        assert forged.rng_transition is None

    occupied = _with_attack_sight(
        request.model_copy(
            update={
                "payload": request.payload.model_copy(
                    update={"target_cell": request.state_snapshot.combat_state.actor_zone[FOE]}
                )
            }
        ),
        loader,
    )
    routed = asyncio.run(evaluate_attack_with_gate(occupied, loader=loader))
    if isinstance(routed, PendingPreAttackChoice):
        assert routed.saves[0].save.target_id == HERO
        assert routed.blocked_target_ids == frozenset({FOE})
    else:
        _, outcome = routed
        assert outcome.status == "accepted", outcome.error
        assert any(isinstance(event, SaveRolled) for event in outcome.proposed_events)


@pytest.mark.parametrize("target_hp", [100, 1])
def test_occupied_aim_verifies_the_same_stages_as_a_named_target(target_hp: int) -> None:
    """Bind occupied-cell roll, damage, and death evidence to the input occupant."""
    base, loader = _current_attack(target_ac=1)
    snapshot = base.state_snapshot
    assert isinstance(snapshot, CombatSnapshot)
    snapshot = snapshot.model_copy(
        update={
            "character_states": tuple(
                actor.model_copy(update={"hp_current": target_hp})
                if actor.entity_id == FOE
                else actor
                for actor in snapshot.character_states
            )
        }
    )
    named = RuleEvaluationRequest.model_validate(
        base.model_copy(
            update={
                "schema_version": "engine-evaluation/49",
                "state_snapshot": snapshot,
                "faerie_fire_visual_facts": (),
            }
        )
    )
    named = named.model_copy(
        update={
            "creature_sight_facts": tuple(
                CreatureSightFact(need=need, visible=True)
                for need in attack_fact_needs(named, loader)
            )
        }
    )
    aimed = RuleEvaluationRequest.model_validate(
        named.model_copy(
            update={
                "payload": named.payload.model_copy(
                    update={"target_id": None, "target_cell": snapshot.combat_state.actor_zone[FOE]}
                )
            }
        )
    )
    expected = asyncio.run(evaluate(named, loader=loader))
    result = asyncio.run(evaluate(aimed, loader=loader))
    assert expected.status == result.status == "accepted"
    assert result.stage_facts is not None
    assert result.stage_facts.coverage == "complete"
    assert result.stage_facts == expected.stage_facts
    assert result.proposed_events == expected.proposed_events
    assert result.state_delta == expected.state_delta
    assert result.rng_transition == expected.rng_transition
    assert any(isinstance(event, DamageApplied) for event in result.proposed_events)
    assert any(isinstance(event, Death) for event in result.proposed_events) == (target_hp == 1)
    result.verify_request(aimed)

    other_cell = aimed.model_copy(
        update={"payload": aimed.payload.model_copy(update={"target_cell": "0,1"})}
    )
    with pytest.raises(ValueError, match="exactly one aim cell occupant"):
        result.verify_request(other_cell)

    forged = result.model_copy(
        update={
            "proposed_events": tuple(
                event.model_copy(update={"target_id": HERO})
                if isinstance(event, AttackRolled)
                else event
                for event in result.proposed_events
            )
        }
    )
    with pytest.raises(ValueError, match="attack event differs from basic request"):
        forged.verify_request(aimed)


def test_ward_profile_accepts_canonical_application_and_rejects_tampered_dc() -> None:
    """Preflight distinguishes a verified active ward from a forged bound effect."""
    base, _ = _current_attack()
    loader = MemoryAssetLoader(
        items=[synthetic_loader().get_weapon(WEAPON)],
        spells=[BundledAssetLoader().get_spell("sanctuary")],
    )
    target = combatant(next(a for a in base.state_snapshot.character_states if a.entity_id == FOE))
    ward = sanctuary_application(target, FOE, "wis", loader)
    snapshot = base.state_snapshot.model_copy(update={"effect_states": (ward,)})
    payload = CombatIntentPayload(
        intent_type="attack", weapon_instance_id="weapon:held", target_id=FOE
    )
    accepted = prepare_attack(snapshot, HERO, payload, loader)
    assert accepted.status == "accepted", accepted.error
    invalid = snapshot.model_copy(
        update={"effect_states": (ward.model_copy(update={"flags": {}}),)}
    )
    rejected = prepare_attack(invalid, HERO, payload, loader)
    assert rejected.status == "unsupported"
    assert rejected.error is not None
    assert "Sanctuary application differs" in rejected.error.reason


def test_ward_and_bless_are_admitted_as_distinct_verified_rule_families() -> None:
    """A valid save and attack die source composes with the current Ward gate."""
    base, _ = _current_attack()
    bundled = BundledAssetLoader()
    loader = MemoryAssetLoader(
        items=[synthetic_loader().get_weapon(WEAPON)],
        spells=[bundled.get_spell("sanctuary"), bundled.get_spell("bless")],
    )
    target = combatant(next(a for a in base.state_snapshot.character_states if a.entity_id == FOE))
    ward = sanctuary_application(target, FOE, "wis", loader)
    bless = effect_state(
        passive_effect_to_active_effect(
            bundled.get_spell("bless").passive_effects[0],
            target_id=HERO,
            caster_id="caster:blessing",
            concentration=True,
        )
    )
    snapshot = base.state_snapshot.model_copy(update={"effect_states": (ward, bless)})
    payload = CombatIntentPayload(
        intent_type="attack", weapon_instance_id="weapon:held", target_id=FOE
    )
    admission = prepare_attack(snapshot, HERO, payload, loader)
    assert admission.status == "accepted", admission.error


def test_ward_and_cast_longstrider_keep_reviewed_walk_projection() -> None:
    """A produced world effect stays valid when the target also has Sanctuary."""
    from tests.test_stateless_attack_active_effects import _world_effect_wire

    wire, produced, world_loader = _world_effect_wire(FOE)
    bundled = BundledAssetLoader()
    loader = MemoryAssetLoader(
        items=[synthetic_loader().get_weapon(WEAPON)],
        spells=[world_loader.get_spell("longstrider"), bundled.get_spell("sanctuary")],
    )
    snapshot = RuleEvaluationRequest.model_validate_json(json.dumps(wire)).state_snapshot
    target = combatant(next(a for a in snapshot.character_states if a.entity_id == FOE))
    ward = sanctuary_application(target, FOE, "wis", loader)
    longstrider = EffectState.model_validate_json(json.dumps(produced))
    snapshot = snapshot.model_copy(update={"effect_states": (ward, longstrider)})
    payload = CombatIntentPayload(
        intent_type="attack", weapon_instance_id="weapon:held", target_id=FOE
    )
    admission = prepare_attack(snapshot, HERO, payload, loader)
    assert admission.status == "accepted", admission.error
    assert admission.plan.target_walk_bonus == 10
    forged = longstrider.model_copy(update={"changes": ()})
    invalid = prepare_attack(
        snapshot.model_copy(update={"effect_states": (ward, forged)}), HERO, payload, loader
    )
    assert invalid.status == "unsupported"
    assert invalid.error is not None


def test_authorized_ward_query_exposes_condition_without_private_dc() -> None:
    """The same admitted target may disclose a gate but never roll its save."""
    base, _ = _current_attack()
    loader = MemoryAssetLoader(
        items=[synthetic_loader().get_weapon(WEAPON)],
        spells=[BundledAssetLoader().get_spell("sanctuary")],
    )
    target = combatant(next(a for a in base.state_snapshot.character_states if a.entity_id == FOE))
    ward = sanctuary_application(target, FOE, "wis", loader)
    snapshot = base.state_snapshot.model_copy(update={"effect_states": (ward,)})
    query = ActionAvailabilityRequest(
        schema_version="engine-availability/18",
        session_id=base.session_id,
        operation_kind="combat.intent",
        actor_id=base.actor_id,
        payload=base.payload,
        state_snapshot=snapshot,
        ruleset_binding=base.ruleset_binding,
        include_hit_preview=True,
        faerie_fire_visual_facts=(),
    )
    from dnd5e_engine.evaluation_ruleset import ruleset_binding

    query = query.model_copy(update={"ruleset_binding": ruleset_binding(loader)})
    result = query_action_availability(query, loader=loader)
    assert result.status == "available", result.reason
    assert result.pre_attack_gate is not None
    assert result.pre_attack_gate.status == "known"
    assert result.pre_attack_gate.rule == "sanctuary"
    assert result.pre_attack_gate.ability == "wis"
    assert "sanctuary_save_dc" not in result.model_dump_json()


@pytest.mark.parametrize("hasted_target,grant", [(FOE, False), (HERO, True)])
def test_ward_and_haste_keep_both_effects_through_attack_delta(
    hasted_target: str, grant: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Haste owner's graph can change while a separate ward stays exact."""
    from dnd5e_engine.evaluation_concentration import concentration_delta
    from dnd5e_engine.evaluation_projection import EvaluationInvariantError
    from dnd5e_engine.evaluation_ruleset import ruleset_binding
    from dnd5e_engine.events import AttackRolled
    from tests.test_stateless_haste import haste_case, step

    request, haste_loader = haste_case(target=hasted_target)
    request, _ = step(request, haste_loader)
    spells = [haste_loader.get_spell(s) for s in haste_loader.list_slugs("spells")]
    loader = MemoryAssetLoader(
        items=[haste_loader.get_item(s) for s in haste_loader.list_slugs("items")],
        spells=[*spells, BundledAssetLoader().get_spell("sanctuary")],
        classes=[haste_loader.get_class(s) for s in haste_loader.list_slugs("classes")],
        subclasses=[haste_loader.get_subclass(s) for s in haste_loader.list_slugs("subclasses")],
        features=[haste_loader.get_feature(s) for s in haste_loader.list_slugs("features")],
        conditions=[haste_loader.get_condition(s) for s in haste_loader.list_slugs("conditions")],
    )
    snapshot = request.state_snapshot
    haste_effect = snapshot.effect_states[0]
    target = combatant(next(a for a in snapshot.character_states if a.entity_id == FOE))
    ward = sanctuary_application(target, FOE, "wis", loader)
    state = snapshot.combat_state
    state = state.model_copy(update={"current_turn_index": state.initiative_ids.index(HERO)})
    snapshot = snapshot.model_copy(
        update={"effect_states": (*snapshot.effect_states, ward), "combat_state": state}
    )
    actor = next(a for a in snapshot.character_states if a.entity_id == HERO)
    payload = CombatIntentPayload(
        intent_type="attack",
        weapon_instance_id=actor.held_weapon_instance_id,
        target_id=FOE,
        action_grant=(haste_effect.id, haste_effect.origin) if grant else None,
    )
    request = RuleEvaluationRequest.model_validate(
        request.model_copy(
            update={
                "schema_version": "engine-evaluation/49",
                "actor_id": HERO,
                "payload": payload,
                "state_snapshot": snapshot,
                "ruleset_binding": ruleset_binding(loader),
                "faerie_fire_visual_facts": (),
            }
        )
    )
    admission = prepare_attack(snapshot, HERO, payload, loader)
    assert admission.status == "accepted", admission.error
    assert admission.plan.effect_profile == "haste"
    request = request.model_copy(
        update={
            "creature_sight_facts": tuple(
                CreatureSightFact(need=need, visible=True)
                for need in attack_fact_needs(request, loader)
            )
        }
    )
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "accepted", result.error
    assert any(isinstance(e, AttackRolled) for e in result.proposed_events)
    assert all(
        op.kind != "combat.effect_lifecycle_update"
        or op.identity != (ward.target_id, ward.id, ward.origin)
        for op in result.state_delta.operations
    )
    changed_ward = ward.model_copy(update={"flags": {}})
    changed = snapshot.model_copy(
        update={"effect_states": (*snapshot.effect_states[:-1], changed_ward)}
    )
    with pytest.raises(EvaluationInvariantError, match="Sanctuary ward changed"):
        concentration_delta(snapshot, changed)
    if grant:
        from dnd5e_engine.evaluation import (
            PendingPreAttackChoice,
            evaluate_attack_with_gate,
            resume_attack_after_gate,
        )
        from dnd5e_engine.evaluation_pre_attack import prepare_pre_attack, resolve_pre_attack
        from dnd5e_engine.evaluation_rng import RNGState
        from dnd5e_engine.events import SaveRolled
        from tests.test_stateless_attack import apply_delta

        gate = prepare_pre_attack(snapshot, admission.plan, loader)
        assert gate is not None
        for seed in range(20):
            staged_rng = random.Random(seed)
            mocked_save = resolve_pre_attack(gate, staged_rng)
            if mocked_save.decision == "choose_or_lose":
                break
        else:
            raise AssertionError("no deterministic failed Sanctuary save")
        # Inject the checked typed save outcome to test gate orchestration
        # independently; the production save resolver is not mocked in code.
        monkeypatch.setattr(
            "dnd5e_engine.evaluation.resolve_pre_attack",
            lambda _gate, rng: (rng.setstate(staged_rng.getstate()), mocked_save)[1],
        )
        trial = request.model_copy(
            update={
                "rng_context": request.rng_context.model_copy(
                    update={"state": RNGState.capture(random.Random(seed))}
                )
            }
        )
        pending = asyncio.run(evaluate_attack_with_gate(trial, loader=loader))
        assert isinstance(pending, PendingPreAttackChoice)
        final_request, forfeited = asyncio.run(
            resume_attack_after_gate(pending, None, loader=loader)
        )
        assert final_request == trial
        assert forfeited.status == "accepted", forfeited.error
        assert any(isinstance(e, SaveRolled) for e in forfeited.proposed_events)
        assert not any(isinstance(e, AttackRolled) for e in forfeited.proposed_events)
        after = apply_delta(snapshot, forfeited)
        before_actor = next(a for a in snapshot.character_states if a.entity_id == HERO)
        after_actor = next(a for a in after.character_states if a.entity_id == HERO)
        mark = (haste_effect.id, haste_effect.origin)
        assert mark not in before_actor.action_grants_spent
        assert mark in after_actor.action_grants_spent
        assert after_actor.action_available == before_actor.action_available

        from dnd5e_engine.evaluation_haste_delta import EffectFollowUpCreate

        success_rng = random.Random(0)
        success_save = resolve_pre_attack(gate, success_rng)
        assert success_save.decision == "continue_attack"
        monkeypatch.setattr(
            "dnd5e_engine.evaluation.resolve_pre_attack",
            lambda _gate, rng: (rng.setstate(success_rng.getstate()), success_save)[1],
        )
        success_request = request.model_copy(
            update={
                "rng_context": request.rng_context.model_copy(
                    update={"state": RNGState.capture(random.Random(0))}
                )
            }
        )
        continued = asyncio.run(evaluate_attack_with_gate(success_request, loader=loader))
        assert not isinstance(continued, PendingPreAttackChoice)
        continued_request, continued_result = continued
        assert continued_result.status == "accepted", continued_result.error
        follow_ups = tuple(
            op
            for op in continued_result.state_delta.operations
            if isinstance(op, EffectFollowUpCreate)
        )
        assert len(follow_ups) == 1
        forged = follow_ups[0].model_copy(
            update={"ended_identity": (FOE, "effect:hasted", "forged-origin")}
        )
        forged_result = continued_result.model_copy(
            update={
                "state_delta": continued_result.state_delta.model_copy(
                    update={
                        "operations": tuple(
                            forged if op is follow_ups[0] else op
                            for op in continued_result.state_delta.operations
                        )
                    }
                )
            }
        )
        with pytest.raises(ValueError, match="Haste follow-up differs"):
            forged_result.verify_request(continued_request)


def test_ordinary_sanctuary_forgo_spends_only_admitted_attack_budget() -> None:
    """A failed prehit save can forgo an ordinary attack without an attack d20."""
    from dnd5e_engine.evaluation import (
        PendingPreAttackChoice,
        evaluate_attack_with_gate,
        resume_attack_after_gate,
    )
    from dnd5e_engine.evaluation_rng import RNGState
    from dnd5e_engine.evaluation_ruleset import ruleset_binding
    from dnd5e_engine.events import AttackRolled, SaveRolled
    from tests.test_stateless_attack import apply_delta

    base, _ = _current_attack()
    loader = MemoryAssetLoader(
        items=[synthetic_loader().get_weapon(WEAPON)],
        spells=[BundledAssetLoader().get_spell("sanctuary")],
    )
    target = combatant(next(a for a in base.state_snapshot.character_states if a.entity_id == FOE))
    ward = sanctuary_application(target, FOE, "wis", loader)
    snapshot = base.state_snapshot.model_copy(update={"effect_states": (ward,)})
    request = RuleEvaluationRequest.model_validate(
        base.model_copy(
            update={
                "schema_version": "engine-evaluation/49",
                "state_snapshot": snapshot,
                "ruleset_binding": ruleset_binding(loader),
                "faerie_fire_visual_facts": (),
            }
        )
    )
    request = request.model_copy(
        update={
            "creature_sight_facts": tuple(
                CreatureSightFact(need=need, visible=True)
                for need in attack_fact_needs(request, loader)
            )
        }
    )
    for seed in range(20):
        trial = request.model_copy(
            update={
                "rng_context": request.rng_context.model_copy(
                    update={"state": RNGState.capture(random.Random(seed))}
                )
            }
        )
        pending = asyncio.run(evaluate_attack_with_gate(trial, loader=loader))
        if isinstance(pending, PendingPreAttackChoice):
            break
    else:
        raise AssertionError("no deterministic failed Sanctuary save")
    final_request, result = asyncio.run(resume_attack_after_gate(pending, None, loader=loader))
    assert final_request == trial
    assert result.status == "accepted", result.error
    assert any(isinstance(e, SaveRolled) for e in result.proposed_events)
    assert not any(isinstance(e, AttackRolled) for e in result.proposed_events)
    after = apply_delta(snapshot, result)
    before_actor = next(a for a in snapshot.character_states if a.entity_id == HERO)
    after_actor = next(a for a in after.character_states if a.entity_id == HERO)
    assert before_actor.action_available
    assert not after_actor.action_available


def test_ward_and_hold_keep_ward_while_resolving_held_target_attack() -> None:
    """An actual Hold Person graph and a separate ward reach guarded attack Delta."""
    from dnd5e_engine.evaluation_ruleset import ruleset_binding
    from dnd5e_engine.events import AttackRolled
    from tests.test_stateless_attack import execute
    from tests.test_stateless_attack_concentration import ATTACKER
    from tests.test_stateless_hold_cast import apply_cast, cast_case

    cast_request, _, _, hold_loader = cast_case(seed=0)
    cast_result = execute(cast_request, hold_loader)
    assert cast_result.status == "accepted", cast_result.error
    snapshot = apply_cast(cast_request.state_snapshot, cast_result)
    assert any(e.id == "effect:paralyzed" and e.target_id == HERO for e in snapshot.effect_states)
    wire = snapshot.model_dump(mode="json")
    wire["snapshot_schema_version"] = "engine-snapshot/20"
    wire["casting_state"] = None
    for actor in wire["character_states"]:
        actor.pop("spells_known", None)
        if actor["weapon_in_hands"]:
            held = f"inventory:held:{actor['entity_id']}"
            actor["held_weapon_instance_id"] = held
            wire["inventory_state"]["entries"].append(
                {
                    "instance_id": held,
                    "owner_id": actor["entity_id"],
                    "item_slug": actor["weapon_in_hands"],
                    "quantity": 1,
                    "charges_remaining_per_unit": 0,
                    "accessible": True,
                }
            )
    snapshot = CombatSnapshot.model_validate_json(json.dumps(wire))
    loader = MemoryAssetLoader(
        items=[hold_loader.get_item(s) for s in hold_loader.list_slugs("items")],
        spells=[
            *(hold_loader.get_spell(s) for s in hold_loader.list_slugs("spells")),
            BundledAssetLoader().get_spell("sanctuary"),
        ],
        classes=[hold_loader.get_class(s) for s in hold_loader.list_slugs("classes")],
        subclasses=[hold_loader.get_subclass(s) for s in hold_loader.list_slugs("subclasses")],
        features=[hold_loader.get_feature(s) for s in hold_loader.list_slugs("features")],
        conditions=[hold_loader.get_condition(s) for s in hold_loader.list_slugs("conditions")],
    )
    target = combatant(next(a for a in snapshot.character_states if a.entity_id == HERO))
    ward = sanctuary_application(target, HERO, "wis", loader)
    state = snapshot.combat_state
    state = state.model_copy(
        update={
            "current_turn_index": state.initiative_ids.index(ATTACKER),
            "party_ids": {HERO},
            "encounter_ids": {ATTACKER, FOE},
            "xp_value_by_entity": {ATTACKER: 0, FOE: 0},
        }
    )
    snapshot = snapshot.model_copy(
        update={"effect_states": (*snapshot.effect_states, ward), "combat_state": state}
    )
    actor = next(a for a in snapshot.character_states if a.entity_id == ATTACKER)
    payload = CombatIntentPayload(
        intent_type="attack", weapon_instance_id=actor.held_weapon_instance_id, target_id=HERO
    )
    request = RuleEvaluationRequest.model_validate(
        cast_request.model_copy(
            update={
                "schema_version": "engine-evaluation/49",
                "actor_id": ATTACKER,
                "payload": payload,
                "state_snapshot": snapshot,
                "ruleset_binding": ruleset_binding(loader),
                "faerie_fire_visual_facts": (),
            }
        )
    )
    admission = prepare_attack(snapshot, ATTACKER, payload, loader)
    assert admission.status == "accepted", admission.error
    assert admission.plan.effect_profile == "held_target"
    request = request.model_copy(
        update={
            "creature_sight_facts": tuple(
                CreatureSightFact(need=need, visible=True)
                for need in attack_fact_needs(request, loader)
            )
        }
    )
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "accepted", result.error
    assert any(isinstance(e, AttackRolled) for e in result.proposed_events)
    assert all(
        op.kind != "combat.effect_lifecycle_update"
        or op.identity != (ward.target_id, ward.id, ward.origin)
        for op in result.state_delta.operations
    )
