"""Fact requirements and early stages of the current ordinary attack contract."""

import asyncio
from dataclasses import replace

import pytest
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader

from dnd5e_engine import evaluation_attack, evaluation_availability
from dnd5e_engine.activities.d20 import AdvantageSources
from dnd5e_engine.evaluation import (
    AttackStageFactError,
    evaluate,
    evaluate_attack_with_gate,
)
from dnd5e_engine.evaluation_actor import combatant
from dnd5e_engine.evaluation_attack import (
    attack_fact_needs,
    attack_request_fact_needs,
    prepare_attack_dice_stage,
)
from dnd5e_engine.evaluation_availability import (
    ActionAvailabilityRequest,
    availability_attack_fact_needs,
    availability_attack_request_fact_needs,
    query_action_availability,
)
from dnd5e_engine.evaluation_check_facts import (
    AttackVisualEffectFact,
    CreatureSightFact,
    CreatureSightNeed,
)
from dnd5e_engine.evaluation_contracts import RuleEvaluationRequest
from dnd5e_engine.evaluation_pre_attack import sanctuary_application
from dnd5e_engine.evaluation_preflight import EmptyAttackPlan, prepare_attack
from dnd5e_engine.evaluation_ruleset import ruleset_binding
from dnd5e_engine.evaluation_state import DeathSaveRecord
from dnd5e_engine.events import AttackMissedPosition, RollD20Detail, RollDetail
from dnd5e_engine.outcome import DeathRecord
from dnd5e_engine.spatial import parse_cell
from dnd5e_engine.types.conditions import ActiveCondition
from tests.evaluation_support import FOE, HERO, WEAPON, synthetic_loader
from tests.test_hit_preview import _current_attack


def _ordinary():
    """Use one bound current attack for Query and submit without host reads."""
    base, loader = _current_attack()
    request = RuleEvaluationRequest.model_validate(
        base.model_copy(
            update={"schema_version": "engine-evaluation/49", "faerie_fire_visual_facts": ()}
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
        faerie_fire_visual_facts=(),
    )
    return request, query, loader


def test_position_miss_event_keeps_rolled_and_no_die_shapes_separate() -> None:
    """Old stored roll evidence remains valid, while partial dice cannot masquerade as empty."""
    empty = AttackMissedPosition(attacker_id=HERO, target_cell="0,1")
    assert empty.roll_detail is None
    rolled = AttackMissedPosition(
        attacker_id=HERO,
        target_cell="0,1",
        roll_total=12,
        advantage="normal",
        natural=12,
        modifier=0,
        roll_detail=RollDetail(
            status="rolled", d20=RollD20Detail(faces=[12], kept_index=0), modifiers=[]
        ),
    )
    assert AttackMissedPosition.model_validate(rolled.model_dump()) == rolled
    with pytest.raises(ValueError, match="no-die position miss"):
        AttackMissedPosition(attacker_id=HERO, target_cell="0,1", natural=12)
    with pytest.raises(ValueError, match="complete roll evidence"):
        AttackMissedPosition(
            attacker_id=HERO,
            target_cell="0,1",
            natural=12,
            roll_detail=rolled.roll_detail,
        )


def test_post_gate_missing_facts_stop_before_attack_rng() -> None:
    """A reached 104 error discards its candidate before any roll or event."""
    request, _query, loader = _ordinary()
    needs = attack_fact_needs(request, loader)
    request = request.model_copy(
        update={
            "creature_sight_facts": tuple(
                CreatureSightFact(need=need, visible=True) for need in needs
            )
        }
    )
    calls = []

    def unavailable(current, plan):
        calls.append((current.command_id, plan.target.entity_id))
        raise AttackStageFactError("104", "required attack roll facts remain unavailable")

    current, result = asyncio.run(
        evaluate_attack_with_gate(request, loader=loader, after_gate=unavailable)
    )
    assert calls == [(request.command_id, FOE)]
    assert current == request
    assert result.status == "unsupported"
    assert result.error.code == "attack.stage104_facts"
    assert result.proposed_events == ()
    assert result.rng_transition is None


def test_post_gate_changed_fixed_snapshot_is_typed_stage_error() -> None:
    """The host cannot swap a read version after a candidate gate has run."""
    request, _query, loader = _ordinary()
    request = request.model_copy(
        update={
            "creature_sight_facts": tuple(
                CreatureSightFact(need=need, visible=True)
                for need in attack_fact_needs(request, loader)
            )
        }
    )

    def changed(current, _plan):
        snapshot = current.state_snapshot.model_copy(update={"world_version": 999})
        return current.model_copy(update={"state_snapshot": snapshot})

    current, result = asyncio.run(
        evaluate_attack_with_gate(request, loader=loader, after_gate=changed)
    )
    assert current == request
    assert result.status == "unsupported"
    assert result.error.code == "attack.stage104_facts"
    assert result.proposed_events == ()
    assert result.rng_transition is None


def test_missing_102_facts_never_reach_104_callback() -> None:
    """An unresolved target sight fact stops before any later preparation."""
    request, _query, loader = _ordinary()

    def later(*_args):
        raise AssertionError("104 ran after an unresolved 102 need")

    current, result = asyncio.run(
        evaluate_attack_with_gate(request, loader=loader, after_gate=later)
    )
    assert current == request
    assert result.status == "unsupported"
    assert result.error.code == "attack.stage102_facts"
    assert result.proposed_events == ()
    assert result.rng_transition is None


def test_attack_fact_requirements_reuse_false_and_stop_on_missing_or_wrong_pair() -> None:
    """One read version keeps directed true, false, missing and unrelated distinct."""
    request, query, loader = _ordinary()
    needs = attack_fact_needs(request, loader)
    assert len(needs) == 2
    assert needs == availability_attack_fact_needs(query, loader)
    assert (needs[0].observer_id, needs[0].source_id) == (HERO, FOE)
    assert (needs[1].observer_id, needs[1].source_id) == (FOE, HERO)
    assert query_action_availability(query, loader=loader).hit_preview.status == "unknown"
    missing = asyncio.run(evaluate(request, loader=loader))
    assert missing.status == "unsupported"
    assert missing.rng_transition is None

    false_forward = CreatureSightFact(need=needs[0], visible=False)
    partial = request.model_copy(update={"creature_sight_facts": (false_forward,)})
    assert attack_fact_needs(partial, loader) == (needs[1],)
    assert availability_attack_fact_needs(
        query.model_copy(update={"creature_sight_facts": (false_forward,)}), loader
    ) == (needs[1],)
    assert asyncio.run(evaluate(partial, loader=loader)).rng_transition is None

    complete = partial.model_copy(
        update={
            "creature_sight_facts": (
                false_forward,
                CreatureSightFact(need=needs[1], visible=True),
            )
        }
    )
    assert attack_fact_needs(complete, loader) == ()
    assert asyncio.run(evaluate(complete, loader=loader)).status == "accepted"
    assert (
        query_action_availability(
            query.model_copy(update={"creature_sight_facts": complete.creature_sight_facts}),
            loader=loader,
        ).hit_preview.status
        == "known"
    )

    wrong = CreatureSightFact(need=CreatureSightNeed(observer_id=FOE, source_id=FOE), visible=True)
    unrelated = request.model_copy(
        update={"creature_sight_facts": (*complete.creature_sight_facts, wrong)}
    )
    rejected = asyncio.run(evaluate(unrelated, loader=loader))
    assert rejected.status == "unsupported"
    assert rejected.rng_transition is None
    with pytest.raises(ValueError, match="unique relevant pairs"):
        RuleEvaluationRequest.model_validate(
            complete.model_copy(update={"creature_sight_facts": (false_forward, false_forward)})
        )


def test_visual_missing_vs_confirmed_empty_is_stage_local() -> None:
    """A missing World list makes detail unknown, while confirmed empty proceeds."""
    request, query, loader = _ordinary()
    facts = tuple(
        CreatureSightFact(need=need, visible=True) for need in attack_fact_needs(request, loader)
    )
    request = request.model_copy(update={"creature_sight_facts": facts})
    query = query.model_copy(update={"creature_sight_facts": facts})
    missing = request.model_copy(update={"faerie_fire_visual_facts": None})
    query_missing = query.model_copy(update={"faerie_fire_visual_facts": None})
    assert query_action_availability(query_missing, loader=loader).status == "available"
    assert query_action_availability(query_missing, loader=loader).hit_preview.status == "unknown"
    refused = asyncio.run(evaluate(missing, loader=loader))
    assert refused.status == "unsupported"
    assert refused.rng_transition is None
    assert query_action_availability(query, loader=loader).hit_preview.status == "known"
    assert asyncio.run(evaluate(request, loader=loader)).status == "accepted"


def test_combined_fact_request_prepares_once_and_names_only_missing_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The host can get both World needs without a second target preparation."""
    request, query, loader = _ordinary()
    request = request.model_copy(update={"faerie_fire_visual_facts": None})
    query = query.model_copy(update={"faerie_fire_visual_facts": None})
    calls = 0
    original = evaluation_attack.prepare_attack

    def prepare(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(evaluation_attack, "prepare_attack", prepare)
    formal = attack_request_fact_needs(request, loader)
    assert calls == 1
    assert len(formal.sight) == 2
    assert formal.visual_target_id == FOE
    query_needs = availability_attack_request_fact_needs(query, loader)
    assert calls == 2
    assert query_needs == formal

    known = tuple(CreatureSightFact(need=need, visible=False) for need in formal.sight)
    filled = request.model_copy(
        update={"creature_sight_facts": known, "faerie_fire_visual_facts": ()}
    )
    assert attack_request_fact_needs(filled, loader).sight == ()
    assert attack_request_fact_needs(filled, loader).visual_target_id is None


def test_position_query_stops_before_occupancy_dependent_fact_reads() -> None:
    """A guessed cell does not name a hidden occupant or request its sight."""
    _request, query, loader = _ordinary()
    state = query.state_snapshot.combat_state
    x, y = parse_cell(state.actor_zone[HERO])
    occupied = set(state.actor_zone.values())
    grid = query.state_snapshot.scene_state.grid
    cell = next(
        f"{x + dx},{y + dy}"
        for dx, dy in ((1, 0), (0, 1), (1, 1), (-1, 0), (0, -1))
        if 0 <= x + dx < grid.width
        and 0 <= y + dy < grid.height
        and f"{x + dx},{y + dy}" not in occupied
    )
    position = query.model_copy(
        update={
            "payload": query.payload.model_copy(update={"target_id": None, "target_cell": cell})
        }
    )
    assert availability_attack_request_fact_needs(position, loader).sight == ()
    assert availability_attack_request_fact_needs(position, loader).visual_target_id is None
    result = query_action_availability(position, loader=loader)
    assert result.status == "available"
    assert result.hit_preview.status == "unknown"


def test_existing_early_reaction_refusal_skips_fact_preparation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A previously established reaction gate needs no attack sight or visual read."""
    request, query, loader = _ordinary()
    monkeypatch.setattr(
        evaluation_attack, "ordinary_attack_opportunity_failure", lambda *_: "pending reaction"
    )

    def no_prepare(*_args, **_kwargs):
        raise AssertionError("target preparation ran after the existing reaction refusal")

    monkeypatch.setattr(evaluation_attack, "prepare_attack", no_prepare)
    assert attack_request_fact_needs(request, loader).sight == ()
    assert attack_request_fact_needs(request, loader).visual_target_id is None
    assert availability_attack_request_fact_needs(query, loader).sight == ()
    assert availability_attack_request_fact_needs(query, loader).visual_target_id is None


def test_query_checks_pre_roll_gate_before_hit_projection(monkeypatch: pytest.MonkeyPatch) -> None:
    """A newly triggered gate precedes conditional hit odds without a save draw."""
    request, query, _ = _ordinary()
    loader = MemoryAssetLoader(
        items=[synthetic_loader().get_weapon(WEAPON)],
        spells=[BundledAssetLoader().get_spell("sanctuary")],
    )
    target = combatant(
        next(a for a in request.state_snapshot.character_states if a.entity_id == FOE)
    )
    ward = sanctuary_application(target, FOE, "wis", loader)
    snapshot = request.state_snapshot.model_copy(update={"effect_states": (ward,)})
    query = query.model_copy(
        update={"state_snapshot": snapshot, "ruleset_binding": ruleset_binding(loader)}
    )
    needs = availability_attack_fact_needs(query, loader)
    query = query.model_copy(
        update={
            "creature_sight_facts": tuple(
                CreatureSightFact(need=need, visible=True) for need in needs
            )
        }
    )
    calls: list[str] = []
    original_gate = evaluation_availability.prepare_pre_attack
    original_preview = evaluation_availability.preview_attack_hit

    def gate(*args, **kwargs):
        calls.append("gate")
        return original_gate(*args, **kwargs)

    def preview(*args, **kwargs):
        calls.append("hit")
        return original_preview(*args, **kwargs)

    monkeypatch.setattr(evaluation_availability, "prepare_pre_attack", gate)
    monkeypatch.setattr(evaluation_availability, "preview_attack_hit", preview)
    result = query_action_availability(query, loader=loader)
    assert result.status == "available"
    assert result.pre_attack_gate.status == "known"
    assert result.hit_preview.status == "known"
    assert calls == ["gate", "hit"]

    calls.clear()
    unknown_visual = query.model_copy(update={"faerie_fire_visual_facts": None})
    result = query_action_availability(unknown_visual, loader=loader)
    assert result.pre_attack_gate.status == "known"
    assert result.hit_preview.status == "unknown"
    assert calls == ["gate"]


def test_total_cover_ends_before_gate_hit_and_roll(monkeypatch: pytest.MonkeyPatch) -> None:
    """Known illegal target skips unrelated stages and never consumes RNG."""
    request, query, loader = _ordinary()
    target_cell = request.state_snapshot.combat_state.actor_zone[FOE]
    scene = request.state_snapshot.scene_state
    grid = scene.grid.model_copy(update={"cover_cells": {target_cell: "total"}})
    snapshot = request.state_snapshot.model_copy(
        update={"scene_state": scene.model_copy(update={"grid": grid})}
    )
    request = request.model_copy(update={"state_snapshot": snapshot})
    query = query.model_copy(update={"state_snapshot": snapshot})

    def later_stage(*_args, **_kwargs):
        raise AssertionError("later attack stage ran after target rejection")

    monkeypatch.setattr(evaluation_availability, "prepare_pre_attack", later_stage)
    monkeypatch.setattr(evaluation_availability, "preview_attack_hit", later_stage)
    assert availability_attack_fact_needs(query, loader) == ()
    assert attack_fact_needs(request, loader) == ()
    available = query_action_availability(query, loader=loader)
    assert available.status == "unavailable"
    assert available.hit_preview.status == "unknown"
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "rejected"
    assert result.rng_transition is None
    assert not result.proposed_events


@pytest.mark.parametrize("stable", [False, True])
def test_ruo102_ordinary_target_does_not_require_opposing_side_or_positive_hp(
    stable: bool,
) -> None:
    """Target admission follows life and binding, not side membership or positive HP."""
    request, _query, loader = _ordinary()
    snapshot = request.state_snapshot
    state = snapshot.combat_state
    same_side = state.model_copy(update={"party_ids": {HERO, FOE}, "encounter_ids": set()})
    target = next(a for a in snapshot.character_states if a.entity_id == FOE)
    dying = target.model_copy(
        update={
            "entity_type": "Character",
            "hp_current": 0,
            "death_saves": DeathSaveRecord(
                successes=3 if stable else 0,
                failures=0 if stable else 1,
                is_stable=stable,
            ),
            "conditions": [
                *target.conditions,
                ActiveCondition(
                    condition="unconscious",
                    source_entity_id="implied:event",
                    scope="combat",
                    applied_round=state.round_number,
                ),
            ],
        }
    )
    for candidate in (
        snapshot.model_copy(update={"combat_state": same_side}),
        snapshot.model_copy(
            update={
                "combat_state": same_side.model_copy(
                    update={"monster_slug_by_entity": {}, "xp_value_by_entity": {}}
                ),
                "character_states": tuple(
                    dying if a.entity_id == FOE else a for a in snapshot.character_states
                ),
            }
        ),
    ):
        admitted = prepare_attack(candidate, HERO, request.payload, loader, common_weapons=True)
        assert admitted.status == "accepted", admitted.error
    dead = snapshot.model_copy(
        update={
            "character_states": tuple(
                target.model_copy(update={"hp_current": 0, "is_alive": False})
                if a.entity_id == FOE
                else a
                for a in snapshot.character_states
            ),
            "combat_state": state.model_copy(
                update={
                    "dead_ids": {FOE},
                    "deaths_recorded": [
                        DeathRecord(
                            target_id=FOE,
                            target_kind=target.entity_type.lower(),
                            location_id=snapshot.scene_state.scene_id,
                            reason="instant_kill",
                            killer_id=HERO,
                        )
                    ],
                }
            ),
        }
    )
    refused = prepare_attack(dead, HERO, request.payload, loader, common_weapons=True)
    assert refused.error.code == "target_invalid", refused.error


def test_ruo102_stage_handoff_and_missing_position_are_distinct() -> None:
    """A complete fixed snapshot has geometry; an omitted position never means no cover."""
    request, _query, loader = _ordinary()
    snapshot = request.state_snapshot
    admitted = prepare_attack(snapshot, HERO, request.payload, loader, common_weapons=True)
    assert admitted.status == "accepted", admitted.error
    assert admitted.plan.distance_ft is not None
    assert admitted.plan.range_band == "melee"
    assert admitted.plan.cover_ac_bonus == 0
    missing = snapshot.model_copy(
        update={
            "combat_state": snapshot.combat_state.model_copy(
                update={"actor_zone": {HERO: snapshot.combat_state.actor_zone[HERO]}}
            )
        }
    )
    assert (
        prepare_attack(missing, HERO, request.payload, loader, common_weapons=True).error.code
        == "attack.position"
    )
    assert evaluation_attack.attack_stage_fact_needs(
        missing, HERO, request.payload, loader
    ).position_ids == (FOE,)
    with pytest.raises(ValueError):
        type(snapshot).model_validate(missing.model_dump())


def test_ruo102_confirmed_empty_cell_requests_no_attack_dice_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The target stage hands a known empty aim downstream without asking 106."""
    request, _query, loader = _ordinary()
    state = request.state_snapshot.combat_state
    origin = state.actor_zone[HERO]
    x, y = parse_cell(origin)
    cell = next(
        f"{x + dx},{y + dy}"
        for dx, dy in ((1, 0), (0, 1), (1, 1), (-1, 0))
        if f"{x + dx},{y + dy}" not in state.actor_zone.values()
    )
    intent = request.payload.model_copy(update={"target_id": None, "target_cell": cell})
    admitted = prepare_attack(request.state_snapshot, HERO, intent, loader, common_weapons=True)
    assert admitted.status == "accepted", admitted.error
    assert isinstance(admitted.plan, EmptyAttackPlan)
    assert admitted.plan.target_cell == cell
    assert (
        evaluation_attack.attack_stage_fact_needs(
            request.state_snapshot, HERO, intent, loader
        ).sight
        == ()
    )
    monkeypatch.setattr(
        evaluation_attack,
        "_attack_dice_sources_for_plan",
        lambda *_args, **_kwargs: pytest.fail("empty aim called 106"),
    )
    stage = prepare_attack_dice_stage(request.state_snapshot, intent, admitted)
    assert stage.status == "not_required"


@pytest.mark.parametrize(
    ("sources", "mode"),
    [
        (AdvantageSources(), "normal"),
        (AdvantageSources(advantage=("attacker:Invisible",)), "advantage"),
        (AdvantageSources(disadvantage=("range:long",)), "disadvantage"),
        (
            AdvantageSources(
                advantage=("attacker:Invisible", "target:Prone"),
                disadvantage=("range:long", "attacker:Poisoned"),
            ),
            "normal",
        ),
    ],
)
def test_ruo102_dice_source_seam_preserves_106_result_and_context(
    sources, mode, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only an admitted actual target calls the current source-rule seam."""
    request, _query, loader = _ordinary()
    snapshot = request.state_snapshot
    admission = prepare_attack(snapshot, HERO, request.payload, loader, common_weapons=True)
    calls = []

    def fixed_sources(given_snapshot, intent, plan, facts, **kwargs):
        calls.append((given_snapshot, intent, plan, facts, kwargs))
        return sources

    monkeypatch.setattr(evaluation_attack, "_attack_dice_sources_for_plan", fixed_sources)
    pending = prepare_attack_dice_stage(
        snapshot,
        request.payload,
        admission,
        loader=loader,
        visual_facts=(),
    )
    assert pending.status == "unknown"
    assert len(pending.fact_needs.sight) == 2
    assert not calls
    facts = tuple(CreatureSightFact(need=need, visible=True) for need in pending.fact_needs.sight)
    known = prepare_attack_dice_stage(
        snapshot,
        request.payload,
        admission,
        facts,
        loader=loader,
        visual_facts=(),
    )
    assert known.status == "known"
    assert (known.mode, known.advantage_sources, known.disadvantage_sources) == (
        mode,
        sources.advantage,
        sources.disadvantage,
    )
    assert len(calls) == 1
    assert calls[0][0] is snapshot
    assert calls[0][1] is request.payload
    assert calls[0][2].target.entity_id == FOE
    assert calls[0][2].range_band == admission.plan.range_band
    assert calls[0][3] == facts
    assert calls[0][4]["visual_facts"] == ()
    monkeypatch.setattr(evaluation_attack, "_attack_dice_sources_for_plan", lambda *_a, **_kw: None)
    unknown = prepare_attack_dice_stage(
        snapshot,
        request.payload,
        admission,
        facts,
        loader=loader,
        visual_facts=(),
    )
    assert unknown.status == "unknown"


def test_ruo102_directional_view_fact_is_consumed_without_recomputing_visibility() -> None:
    """Fixed A-to-B false differs from missing and from B-to-A true."""
    request, _query, loader = _ordinary()
    snapshot = request.state_snapshot
    admission = prepare_attack(snapshot, HERO, request.payload, loader, common_weapons=True)
    needs = evaluation_attack.attack_stage_fact_needs(snapshot, HERO, request.payload, loader).sight
    assert [(need.observer_id, need.source_id) for need in needs[:2]] == [
        (HERO, FOE),
        (FOE, HERO),
    ]
    reverse = CreatureSightFact(need=needs[1], visible=True)
    incomplete = prepare_attack_dice_stage(
        snapshot, request.payload, admission, (reverse,), loader=loader, visual_facts=()
    )
    assert incomplete.status == "unknown"
    assert incomplete.fact_needs.sight == (needs[0],)
    unseen = CreatureSightFact(need=needs[0], visible=False)
    resolved = prepare_attack_dice_stage(
        snapshot,
        request.payload,
        admission,
        (unseen, reverse),
        loader=loader,
        visual_facts=(),
    )
    assert resolved.status == "known"
    assert resolved.mode == "disadvantage"


def test_attack_dice_stage_requires_bound_loader_for_visual_sources() -> None:
    request, _query, loader = _ordinary()
    snapshot = request.state_snapshot
    admission = prepare_attack(snapshot, HERO, request.payload, loader, common_weapons=True)
    assert admission.status == "accepted", admission.error
    sight = tuple(
        CreatureSightFact(need=need, visible=True) for need in attack_fact_needs(request, loader)
    )
    visual = AttackVisualEffectFact(
        source_id="visual:one",
        effect_id="outlined",
        spell_id="faerie-fire",
        target_id=FOE,
        active=True,
        visible_attack_advantage=True,
        suppresses_invisible=True,
    )
    assert (
        prepare_attack_dice_stage(
            snapshot, request.payload, admission, sight, visual_facts=()
        ).status
        == "known"
    )
    with pytest.raises(ValueError, match="visual attack facts require a verified loader"):
        prepare_attack_dice_stage(
            snapshot, request.payload, admission, sight, visual_facts=(visual,)
        )


@pytest.mark.parametrize(("cover", "bonus"), [("none", 0), ("half", 2), ("three_quarters", 5)])
def test_ruo102_cover_handoff_is_one_applicable_bonus(cover, bonus) -> None:
    """The admitted plan carries the strongest authored cover as one AC addition."""
    request, _query, loader = _ordinary()
    snapshot = request.state_snapshot
    destination = snapshot.combat_state.actor_zone[FOE]
    grid = snapshot.scene_state.grid.model_copy(
        update={"cover_cells": {destination: cover} if cover != "none" else {}}
    )
    candidate = snapshot.model_copy(
        update={"scene_state": snapshot.scene_state.model_copy(update={"grid": grid})}
    )
    admitted = prepare_attack(candidate, HERO, request.payload, loader, common_weapons=True)
    assert admitted.status == "accepted", admitted.error
    assert admitted.plan.cover == cover
    assert admitted.plan.cover_ac_bonus == bonus


def test_ruo102_single_range_ranged_action_is_normal_band() -> None:
    """An NPC ranged action with one maximum range is ranged, not melee."""
    request, _query, loader = _ordinary()
    admitted = prepare_attack(
        request.state_snapshot, HERO, request.payload, loader, common_weapons=True
    )
    plan = admitted.plan
    ranged = plan.activity.model_copy(
        update={
            "attack": plan.activity.attack.model_copy(
                update={"type": plan.activity.attack.type.model_copy(update={"value": "ranged"})}
            )
        }
    )
    assert replace(plan, activity=ranged, range_bands_ft=None).range_band == "normal"
