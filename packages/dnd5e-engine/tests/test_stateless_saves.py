"""R15 Save mechanics, independent expectations, Legacy parity and isolation."""

import asyncio
import json
import random
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace

import pytest
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader
from dnd5e_srd_data.schema.common import SaveActivity, SaveBlock, SaveDcBlock
from dnd5e_srd_data.schema.monster import MonsterTraitMechanic
from pydantic import ValidationError

from dnd5e_engine import evaluation_saves
from dnd5e_engine import orchestrator as orch
from dnd5e_engine.activities.actor_stats import _SCORE_ATTR
from dnd5e_engine.activities.build_context import build_activity_context
from dnd5e_engine.activities.effects import passive_effect_to_active_effect
from dnd5e_engine.activities.save import resolve_save
from dnd5e_engine.effect_lifecycle import conditions_after_effect_application
from dnd5e_engine.evaluation import evaluate_bound_save
from dnd5e_engine.evaluation_contracts import (
    DirectMechanismEffect,
    MechanismSaveNotApplicable,
    MechanismSaveSource,
    RadialMechanismPulse,
    RuleEvaluationRequest,
    RuleEvaluationResult,
    SaveCoverObstacle,
    SaveGeometryFact,
    SaveNotApplicable,
    SavePayload,
)
from dnd5e_engine.evaluation_effects import effect_state
from dnd5e_engine.evaluation_region_effect import (
    plan_region_condition_transition,
    region_condition_identity,
)
from dnd5e_engine.evaluation_rng import RNGState
from dnd5e_engine.evaluation_ruleset import get_default_ruleset, ruleset_binding
from dnd5e_engine.evaluation_state import ConditionRecord, NonCombatSnapshot
from dnd5e_engine.events import SaveRolled
from dnd5e_engine.types.conditions import ActiveCondition
from dnd5e_engine.types.effects import ActiveEffect
from tests.evaluation_support import FOE, HERO, synthetic_loader
from tests.test_stateless_attack import execute, request_and_live
from tests.test_stateless_item_closure_core import isolate
from tests.test_stateless_spell_attack import spell_attack_wire


def save_loader(*, traits=(), spells=(), extra_conditions=()):
    canonical = BundledAssetLoader()
    source = synthetic_loader()
    return MemoryAssetLoader(
        items=[source.get_item(slug) for slug in source.list_slugs("items")],
        conditions=[
            canonical.get_condition(name)
            for name in (
                "restrained",
                "paralyzed",
                "stunned",
                "petrified",
                "unconscious",
                "incapacitated",
                "prone",
                "exhaustion",
                *extra_conditions,
            )
        ],
        traits=traits,
        spells=spells,
    )


def test_standalone_save_admits_complete_canonical_wizard_one_profile():
    """Use the existing complete Wizard 1 class, grants and resource fixture."""
    from dnd5e_engine.evaluation import evaluate

    wire = spell_attack_wire("fire-bolt")
    snapshot = wire["state_snapshot"]
    snapshot.pop("combat_state")
    snapshot["snapshot_kind"] = "non_combat"
    snapshot["combat_setup"] = None
    snapshot["character_states"] = [snapshot["character_states"][0]]
    wire["operation_kind"] = "rules.save"
    wire["payload"] = {
        "kind": "rules.save",
        "target_id": HERO,
        "ability": "wis",
        "dc": 10,
        "advantage": [],
        "disadvantage": [],
        "is_magical": False,
    }
    request = RuleEvaluationRequest.model_validate_json(json.dumps(wire))
    result = asyncio.run(evaluate(request, loader=get_default_ruleset()))
    assert result.status == "accepted", result.error
    assert result.proposed_events[0].target_id == HERO
    assert result.proposed_events[0].modifier == 2
    incomplete = request.model_copy(
        update={
            "state_snapshot": request.state_snapshot.model_copy(
                update={
                    "character_states": (
                        request.state_snapshot.character_states[0].model_copy(
                            update={"granted_features": ("spellcasting",)}
                        ),
                    )
                }
            )
        }
    )
    rejected = asyncio.run(evaluate(incomplete, loader=get_default_ruleset()))
    assert rejected.status == "unsupported"
    assert rejected.error.code == "save.actor"


def test_standalone_save_admits_bound_cleric_one_guidance_profile():
    """The canonical Cleric 1 casting profile enters the shared save admission."""
    from dnd5e_engine.evaluation import evaluate
    from tests.test_stateless_spell_feature import healing_case

    original, loader, _, _ = healing_case(spell="guidance")
    snapshot = original.state_snapshot.model_dump(mode="json")
    snapshot.pop("combat_state")
    snapshot["snapshot_kind"] = "non_combat"
    snapshot["combat_setup"] = None
    snapshot["character_states"] = [
        actor for actor in snapshot["character_states"] if actor["entity_id"] == HERO
    ]
    request = RuleEvaluationRequest.model_validate_json(
        json.dumps(
            {
                **original.model_dump(mode="json"),
                "operation_kind": "rules.save",
                "state_snapshot": snapshot,
                "payload": {
                    "kind": "rules.save",
                    "target_id": HERO,
                    "ability": "dex",
                    "dc": 10,
                    "advantage": [],
                    "disadvantage": [],
                    "is_magical": False,
                },
            }
        )
    )
    result = asyncio.run(evaluate(request, loader=loader))
    assert result.status == "accepted", result.error


def save_case(
    *,
    ability="str",
    dc=15,
    seed=0,
    npc=False,
    proficiency=True,
    advantage=(),
    disadvantage=(),
    conditions=(),
):
    request, _, live = request_and_live(seed=seed)
    target_id = FOE if npc else HERO
    actors = []
    for a in request.state_snapshot.character_states:
        if a.entity_id == target_id:
            a = a.model_copy(
                update={
                    **{field: 18 for field in _SCORE_ATTR.values()},
                    "proficiency_bonus_override": 3,
                    "entity_type": "NPC" if npc else "Character",
                    "save_proficiencies": [ability] if proficiency else [],
                    "conditions": list(conditions),
                }
            )
            live.initiative = [
                c.model_copy(
                    update={
                        **{field: 18 for field in _SCORE_ATTR.values()},
                        "proficiency_bonus_override": 3,
                        "entity_type": "NPC" if npc else "Character",
                        "save_proficiencies": [ability] if proficiency else [],
                        "conditions": [
                            ActiveCondition.model_validate(c.model_dump()) for c in conditions
                        ],
                    }
                )
                if c.entity_id == target_id
                else c
                for c in live.initiative
            ]
        actors.append(a)
    snapshot = NonCombatSnapshot(
        combat_setup=None,
        snapshot_kind="non_combat",
        character_states=tuple(actors),
        **request.state_snapshot.model_dump(
            exclude={"snapshot_kind", "combat_state", "character_states"}
        ),
    )
    return request.model_copy(
        update={
            "schema_version": "engine-evaluation/24",
            "operation_kind": "rules.save",
            "actor_id": target_id,
            "state_snapshot": snapshot,
            "ruleset_binding": ruleset_binding(save_loader()),
            "payload": SavePayload(
                kind="rules.save",
                target_id=target_id,
                ability=ability,
                dc=dc,
                advantage=advantage,
                disadvantage=disadvantage,
                is_magical=False,
            ),
        }
    ), live


def test_standalone_dex_cover_requires_fixed_directional_geometry():
    """The source side changes cover, while an undeclared save ignores the same map."""
    from dnd5e_engine.evaluation_saves import _prepare_save, _save_cover, save_geometry_need

    request, _ = save_case(ability="dex", seed=11)
    target = request.actor_id
    scene = request.state_snapshot.scene_state
    grid = scene.grid.model_copy(update={"cover_cells": {"1,1": "half"}})
    snapshot = request.state_snapshot.model_copy(
        update={"scene_state": scene.model_copy(update={"grid": grid})}
    )
    request = request.model_copy(update={"state_snapshot": snapshot})
    assert isinstance(_prepare_save(request, save_loader()), tuple)
    payload = request.payload.model_copy(update={"source_id": "source", "requires_cover": True})
    across = request.model_copy(
        update={
            "payload": payload,
            "save_geometry": SaveGeometryFact(
                source_id="source",
                target_id=target,
                scene_id=scene.scene_id,
                source_cell="0,1",
                target_cell="2,1",
            ),
        }
    )
    same_side = across.model_copy(
        update={"save_geometry": across.save_geometry.model_copy(update={"source_cell": "2,0"})}
    )
    assert _save_cover(across) == "half"
    assert _save_cover(same_side) == "none"
    assert save_geometry_need(across, save_loader()) == ("source", target, "actor", False)
    assert save_geometry_need(request, save_loader()) is None
    same_cell = across.model_copy(
        update={"save_geometry": across.save_geometry.model_copy(update={"source_cell": "2,1"})}
    )
    assert _save_cover(same_cell) == "none"
    assert isinstance(_prepare_save(across, save_loader()), tuple)
    missing = across.model_copy(update={"save_geometry": None})
    assert _prepare_save(missing, save_loader())["error"].code == "save.cover"
    total_grid = grid.model_copy(update={"cover_cells": {"1,1": "total"}})
    total = across.model_copy(
        update={
            "state_snapshot": snapshot.model_copy(
                update={"scene_state": scene.model_copy(update={"grid": total_grid})}
            )
        }
    )
    assert _prepare_save(total, save_loader())["error"].code == "save.cover"


def test_mechanism_save_requires_exact_world_geometry_and_has_typed_no_save_outcome():
    request, _ = save_case(ability="dex")
    source = MechanismSaveSource(
        object_id="object.nozzle",
        source_ref="mechanism.fixture",
        effect_reach=DirectMechanismEffect(kind="direct"),
    )
    request = request.model_copy(
        update={
            "payload": request.payload.model_copy(
                update={"source_id": source.object_id, "requires_cover": True}
            ),
            "mechanism_save_source": source,
        }
    )
    loader = save_loader()
    assert evaluation_saves.save_geometry_need(request, loader) == (
        source.object_id,
        request.actor_id,
        "world_object",
        True,
    )
    missing = evaluate_bound_save(request, loader=loader)
    assert missing.status == "unsupported"
    assert missing.rng_transition is None
    geometry = SaveGeometryFact(
        source_id=source.object_id,
        target_id=request.actor_id,
        scene_id=request.state_snapshot.scene_state.scene_id,
        source_cell="0,1",
        target_cell="2,1",
        source_kind="world_object",
        object_cover=(SaveCoverObstacle(object_id="object.block", cell="1,1", degree="total"),),
    )
    full = request.model_copy(update={"save_geometry": geometry})
    full = RuleEvaluationRequest.model_validate_json(full.model_dump_json())
    result = evaluate_bound_save(full, loader=loader)
    result = RuleEvaluationResult.model_validate_json(result.model_dump_json())
    result.verify_request(full)
    assert result.status == "accepted"
    assert result.rng_transition.next_state == request.rng_context.state
    assert result.state_delta.operations == ()
    assert result.proposed_events == (
        MechanismSaveNotApplicable(
            target_id=request.actor_id,
            mechanism_object_id=source.object_id,
            source_ref=source.source_ref,
            reason="total_cover",
        ),
    )
    with pytest.raises(ValueError, match="admitted mechanism save source"):
        result.verify_request(full.model_copy(update={"mechanism_save_source": None}))
    for corrupt in (
        {"source_kind": "actor"},
        {"source_id": "object.fake"},
        {"scene_id": "elsewhere"},
    ):
        invalid = full.model_copy(update={"save_geometry": geometry.model_copy(update=corrupt)})
        rejection = evaluate_bound_save(invalid, loader=loader)
        assert rejection.status == "unsupported"
        assert rejection.rng_transition is None


@pytest.mark.parametrize(
    ("reach", "obstacles", "ability", "expected"),
    [
        (DirectMechanismEffect(kind="direct"), "total", "dex", "total_cover"),
        (DirectMechanismEffect(kind="direct"), "total", "wis", "total_cover"),
        (DirectMechanismEffect(kind="direct"), "three_quarters", "dex", 5),
        (DirectMechanismEffect(kind="direct"), "half", "wis", 0),
        (RadialMechanismPulse(kind="radial_pulse", radius_ft=5), None, "dex", "out_of_range"),
        (RadialMechanismPulse(kind="radial_pulse", radius_ft=10), None, "dex", 0),
    ],
)
def test_explicit_world_save_reach(reach, obstacles, ability, expected):
    """Only a reached target rolls, using Dexterity-only partial cover."""
    original, _ = save_case(ability=ability)
    loader = save_loader()
    wire = original.model_dump(mode="json")
    wire["payload"].update(
        source_id="object.nozzle", source_kind="world_object", effect_reach=reach.model_dump()
    )
    request = RuleEvaluationRequest.model_validate_json(json.dumps(wire))
    assert evaluation_saves.save_geometry_need(request, loader) == (
        "object.nozzle",
        request.actor_id,
        "world_object",
        isinstance(reach, DirectMechanismEffect),
    )
    missing = evaluate_bound_save(request, loader=loader)
    assert (missing.status, missing.error.code) == ("unsupported", "save.cover")
    assert missing.proposed_events == ()
    assert missing.rng_transition is None
    wire["save_geometry"] = {
        "source_id": "object.nozzle",
        "source_kind": "world_object",
        "target_id": request.actor_id,
        "scene_id": request.state_snapshot.scene_state.scene_id,
        "source_cell": "0,1",
        "target_cell": "2,1",
        "object_cover": (
            [{"object_id": "object.block", "cell": "1,1", "degree": obstacles}]
            if obstacles is not None
            else []
        ),
    }
    request = RuleEvaluationRequest.model_validate_json(json.dumps(wire))
    result = evaluate_bound_save(request, loader=loader)
    result = RuleEvaluationResult.model_validate_json(result.model_dump_json())
    result.verify_request(request)
    assert result.status == "accepted", result
    assert result.state_delta.operations == ()
    (event,) = result.proposed_events
    if isinstance(expected, str):
        assert event == SaveNotApplicable(
            target_id=request.actor_id,
            source_id="object.nozzle",
            source_kind="world_object",
            reason=expected,
        )
        assert result.rng_transition.next_state == request.rng_context.state
        assert not result.rng_transition.state_changed
        wire["payload"]["effect_reach"] = None
        altered = RuleEvaluationRequest.model_validate_json(json.dumps(wire))
        with pytest.raises(ValueError, match="adjudicated save source and reach"):
            result.verify_request(altered)
    else:
        assert isinstance(event, SaveRolled)
        assert result.rng_transition.state_changed
        assert (
            sum(mod.value for mod in event.roll_detail.modifiers if mod.source == "cover")
            == expected
        )


def test_action_bound_save_keeps_verified_inspiration_for_later_choice():
    """A valid held grant is inert for the original roll in an action continuation."""
    from dnd5e_engine.activities.effects import passive_effect_to_active_effect
    from dnd5e_engine.evaluation import evaluate_bound_action_save

    request, _ = save_case(ability="dex", seed=3)
    canonical = BundledAssetLoader()
    feature = canonical.get_feature("bardic-inspiration")
    base = save_loader()
    loader = MemoryAssetLoader(
        items=[base.get_item(s) for s in base.list_slugs("items")],
        conditions=[base.get_condition(s) for s in base.list_slugs("conditions")],
        features=[feature],
    )
    effect = effect_state(
        passive_effect_to_active_effect(
            feature.passive_effects[0],
            target_id=request.actor_id,
            caster_id="bard",
            extra_flags={"bardic_inspiration": {"grant_id": "grant.1", "die_sides": 8}},
        )
    )
    request = request.model_copy(
        update={
            "state_snapshot": request.state_snapshot.model_copy(
                update={"effect_states": (effect,)}
            ),
            "ruleset_binding": ruleset_binding(loader),
        }
    )
    assert evaluate_bound_save(request, loader=loader).error.code == "save.choice"
    result = evaluate_bound_action_save(request, loader=loader)
    assert result.status == "accepted", result.error
    assert result.proposed_events[0].roll_detail.status == "rolled"


def legacy_save(request, live):
    payload = request.payload
    target = next(a for a in live.initiative if a.entity_id == request.actor_id)
    hydration = orch._build_hydration_payload(live, caster=target)
    events = []
    rng = request.rng_context.state.restore()
    ctx = build_activity_context(
        target,
        [target],
        rng=rng,
        event_emitter=events.append,
        slot_level=None,
        base_spell_level=None,
        spellcasting_ability=None,
        concentration=False,
        source_passive_effects=[],
        spell_book={},
        save_modifiers=hydration["save_modifiers"],
        passive_damage_modifiers={},
        d20_test_penalty=hydration["d20_test_penalty"],
        save_dc_override=payload.dc,
    )
    adv = dict(ctx.passive_save_adv)
    dis = dict(ctx.passive_save_dis)
    if payload.advantage:
        adv[target.entity_id] = [payload.ability.upper()]
    if payload.disadvantage:
        dis[target.entity_id] = [payload.ability.upper()]
    ctx = replace(ctx, passive_save_adv=adv, passive_save_dis=dis)
    resolve_save(
        SaveActivity(
            id="explicit-existing-save",
            save=SaveBlock(
                ability=[payload.ability],
                dc=SaveDcBlock(calculation="flat", formula=str(payload.dc)),
            ),
        ),
        ctx,
    )
    return next(e for e in events if isinstance(e, SaveRolled)), RNGState.capture(rng)


@pytest.mark.parametrize("ability", list(_SCORE_ATTR))
@pytest.mark.parametrize("npc", [False, True])
@pytest.mark.parametrize("proficiency", [False, True])
@pytest.mark.parametrize("mode", ["normal", "advantage", "disadvantage", "both"])
def test_six_abilities_pc_npc_shared_resolver_parity(monkeypatch, ability, npc, proficiency, mode):
    adv, dis = mode in {"advantage", "both"}, mode in {"disadvantage", "both"}
    request, live = save_case(
        ability=ability,
        npc=npc,
        proficiency=proficiency,
        advantage=("flag",) if adv else (),
        disadvantage=("flag",) if dis else (),
    )
    old, old_rng = legacy_save(request, live)
    before = deepcopy(request)
    with monkeypatch.context() as scoped:
        isolate(scoped)
        result = execute(request, save_loader())
        assert result == execute(request, save_loader())
    assert result.status == "accepted"
    assert result.state_delta.operations == ()
    (event,) = result.proposed_events
    # Random(0): first=13, second=14. Saves have no natural-1/20 override.
    natural = 14 if mode == "advantage" else 13
    modifier = 7 if proficiency else 4
    assert event.natural == natural
    assert event.modifier == modifier
    assert event.roll_total == natural + modifier
    assert event.succeeded == (natural + modifier >= 15)
    assert event.advantage_sources == (["flag"] if adv else [])
    assert event.disadvantage_sources == (["flag"] if dis else [])
    assert event.model_dump(
        exclude={"roll_detail", "advantage_sources", "disadvantage_sources"}
    ) == old.model_dump(exclude={"roll_detail", "advantage_sources", "disadvantage_sources"})
    assert event.roll_detail.status == "rolled"
    assert event.roll_detail.d20.faces == (
        [13, 14] if mode in {"advantage", "disadvantage"} else [13]
    )
    assert event.roll_detail.d20.kept_index == (1 if mode == "advantage" else 0)
    assert [(m.source, m.value) for m in event.roll_detail.modifiers] == [
        ("ability", 4),
        ("save_proficiency", 3 if proficiency else 0),
    ]
    assert event.roll_total == event.natural + sum(m.value for m in event.roll_detail.modifiers)
    assert result.rng_transition.next_state == old_rng
    independent_rng = random.Random(0)
    for _ in range(2 if mode in {"advantage", "disadvantage"} else 1):
        independent_rng.randint(1, 20)
    assert result.rng_transition.next_state == RNGState.capture(independent_rng)
    assert request == before
    assert RuleEvaluationRequest.model_validate_json(request.model_dump_json()) == request
    assert RuleEvaluationResult.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize(
    ("seed", "dc", "natural", "success"),
    [(31, 0, 1, True), (5, 100, 20, False), (0, 20, 13, True), (0, 21, 13, False)],
)
def test_save_failure_is_accepted_and_no_attack_natural_override(seed, dc, natural, success):
    request, live = save_case(seed=seed, dc=dc)
    result = execute(request, save_loader())
    old, state = legacy_save(request, live)
    assert result.status == "accepted"
    (event,) = result.proposed_events
    assert event.natural == natural
    assert event.succeeded is success
    assert "effect_instance_id" not in event.model_dump(mode="json")
    assert event.model_dump(exclude={"roll_detail"}) == old.model_dump(exclude={"roll_detail"})
    assert result.rng_transition.next_state == state


def condition(name):
    return ConditionRecord(
        condition=name,
        source_entity_id="implied:fixture",
        scope="session",
        duration_rounds=None,
        save_dc=None,
        applied_round=0,
        exhaustion_level=1,
        source_effect_id=None,
    )


@pytest.mark.parametrize("case", ["off_target", "active", "disabled", "mismatched"])
def test_ordinary_save_uses_exact_target_effect_while_concentration_continues(monkeypatch, case):
    """Concentration can be maintained with or without an actual self-targeted Bless."""
    request, _ = save_case(ability="dex")
    spell = BundledAssetLoader().get_spell("bless")
    loader = save_loader(spells=(spell,))
    snapshot = request.state_snapshot
    actor = snapshot.character_states[0].model_copy(
        update={"concentration_effect_id": "effect:blessed"}
    )
    effect = effect_state(
        passive_effect_to_active_effect(
            spell.passive_effects[0],
            target_id=FOE if case == "off_target" else request.actor_id,
            caster_id=request.actor_id,
            concentration=True,
        )
    )
    if case == "disabled":
        effect = effect.model_copy(update={"disabled": True})
    if case == "mismatched":
        effect = effect.model_copy(update={"origin": "unbacked:blessed"})
    request = request.model_copy(
        update={
            "ruleset_binding": ruleset_binding(loader),
            "state_snapshot": snapshot.model_copy(
                update={
                    "character_states": (actor, *snapshot.character_states[1:]),
                    "effect_states": (effect,),
                }
            ),
        }
    )
    if case == "mismatched":
        monkeypatch.setattr(RNGState, "restore", lambda *_: pytest.fail("invalid ward drew RNG"))
        result = execute(request, loader)
        assert result.status == "unsupported"
        assert result.error.code == "save.effects"
        assert result.rng_transition is None
        return
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    (roll,) = result.proposed_events
    assert [item.source for item in roll.roll_detail.modifiers if item.kind == "die"] == (
        [f"{effect.id}@{effect.origin}"] if case == "active" else []
    )
    independent = random.Random(0)
    independent.randint(1, 20)
    if case == "active":
        independent.randint(1, 4)
    assert result.rng_transition.next_state == RNGState.capture(independent)
    assert result.state_delta.operations == ()


@pytest.mark.parametrize(
    "case",
    ["active", "missing", "disabled", "missing_status", "repeat", "foreign_scene", "paralyzed"],
)
def test_ordinary_save_requires_exact_active_region_condition(monkeypatch, case):
    """Only the matching active condition projection can exclude its source from save dice."""
    request, _ = save_case(ability="dex")
    loader = save_loader(extra_conditions=("poisoned",))
    snapshot = request.state_snapshot
    binding = ruleset_binding(loader)
    region = plan_region_condition_transition(
        ruleset_binding=binding,
        scene_id=("scene.other" if case == "foreign_scene" else snapshot.scene_state.scene_id),
        source_id="source.test",
        target_id=request.actor_id,
        entering=True,
        present=False,
        condition_immunities=(),
        loader=loader,
    )
    effect = region.effect
    assert effect is not None
    if case == "disabled":
        effect = effect.model_copy(update={"disabled": True})
    if case == "paralyzed":
        _, effect_id, origin = region_condition_identity(
            snapshot.scene_state.scene_id,
            "source.test",
            request.actor_id,
            rule_ref="condition:paralyzed",
        )
        effect = effect.model_copy(
            update={
                "id": effect_id,
                "origin": origin,
                "name": "Paralyzed",
                "statuses": {"paralyzed"},
            }
        )
    records, _ = conditions_after_effect_application(
        (), effect.id, effect.statuses, scope="session"
    )
    record = ConditionRecord.model_validate(records[0].model_dump())
    if case == "repeat":
        record = record.model_copy(update={"save_dc": 11, "duration_rounds": 3})
    actor = snapshot.character_states[0].model_copy(
        update={"conditions": [] if case == "missing_status" else [record]}
    )
    request = request.model_copy(
        update={
            "ruleset_binding": binding,
            "state_snapshot": snapshot.model_copy(
                update={
                    "character_states": (actor, *snapshot.character_states[1:]),
                    "effect_states": () if case == "missing" else (effect,),
                }
            ),
        }
    )
    if case != "active":
        monkeypatch.setattr(RNGState, "restore", lambda *_: pytest.fail("invalid lineage drew RNG"))
    result = execute(request, loader)
    if case == "active":
        assert result.status == "accepted", result.error
        assert result.proposed_events[0].advantage == "normal"
    else:
        assert result.status == "unsupported"
        assert result.error.code == "save.conditions"
        assert result.rng_transition is None
        assert result.proposed_events == ()


@pytest.mark.parametrize("name", ["paralyzed", "stunned", "petrified", "unconscious"])
@pytest.mark.parametrize("ability", ["str", "dex"])
def test_auto_fail_consumes_no_rng_and_matches_existing_resolver(name, ability):
    request, live = save_case(ability=ability, conditions=(condition(name),))
    result = execute(request, save_loader())
    old, state = legacy_save(request, live)
    assert result.status == "accepted", result.error
    assert result.proposed_events[0].model_dump(exclude={"roll_detail"}) == old.model_dump(
        exclude={"roll_detail"}
    )
    assert result.proposed_events[0].roll_detail.status == "automatic_failure"
    assert result.proposed_events[0].roll_detail.d20 is None
    assert result.proposed_events[0].roll_detail.modifiers == []
    assert old.natural is None
    assert old.succeeded is False
    assert result.rng_transition.next_state == state
    assert state == request.rng_context.state
    assert not result.rng_transition.state_changed


def test_restrained_disadvantage_and_flag_cancel_preserve_provenance():
    request, live = save_case(
        ability="dex", conditions=(condition("restrained"),), advantage=("flag",)
    )
    result = execute(request, save_loader())
    (event,) = result.proposed_events
    assert event.advantage == "normal"
    assert event.natural == 13
    assert event.advantage_sources == ["flag"]
    assert event.disadvantage_sources == ["target:Restrained"]
    old, state = legacy_save(request, live)
    assert event.roll_total == old.roll_total
    assert result.rng_transition.next_state == state


def test_ordinary_save_admits_bound_exhaustion_and_records_flat_penalty():
    """The standalone save uses the same canonical level-one penalty and RNG draw."""
    request, live = save_case(
        ability="dex", dc=18, proficiency=False, conditions=(condition("exhaustion"),)
    )
    result = execute(request, save_loader())
    old, state = legacy_save(request, live)
    assert result.status == "accepted", result.error
    (event,) = result.proposed_events
    assert event.roll_detail.d20.faces == [13]
    assert event.roll_total == old.roll_total == 15
    assert event.succeeded is False
    assert [(part.source, part.value) for part in event.roll_detail.modifiers] == [
        ("ability", 4),
        ("save_proficiency", 0),
        ("exhaustion", -2),
    ]
    assert result.rng_transition.next_state == state


@pytest.mark.parametrize("magical", [False, True])
def test_reviewed_magic_resistance_uses_the_actual_save_kind(magical):
    """A known trait affects magical saves and leaves other saves ordinary."""
    request, _ = save_case(ability="dex", npc=True)
    loader = save_loader(traits=[BundledAssetLoader().get_trait("magic-resistance")])
    snapshot = request.state_snapshot
    snapshot = snapshot.model_copy(
        update={
            "character_states": tuple(
                actor.model_copy(
                    update={"trait_mechanics": [MonsterTraitMechanic.MAGIC_RESISTANCE]}
                )
                if actor.entity_id == FOE
                else actor
                for actor in snapshot.character_states
            )
        }
    )
    request = request.model_copy(
        update={
            "state_snapshot": snapshot,
            "payload": request.payload.model_copy(update={"is_magical": magical}),
            "ruleset_binding": ruleset_binding(loader),
        }
    )
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    (event,) = result.proposed_events
    expected_rng = random.Random(0)
    faces = [expected_rng.randint(1, 20) for _ in range(2 if magical else 1)]
    assert event.roll_detail.d20.faces == faces
    assert event.advantage == ("advantage" if magical else "normal")
    assert event.advantage_sources == (["trait:MagicResistance"] if magical else [])
    assert event.disadvantage_sources == []
    assert event.natural == max(faces)
    assert result.rng_transition.next_state == RNGState.capture(expected_rng)


@pytest.mark.parametrize("bad", ["target", "effect", "condition", "feature", "source", "snapshot"])
def test_refusals_before_rng_or_modifiers(monkeypatch, bad):
    request, _ = save_case()
    snapshot = request.state_snapshot
    actors = list(snapshot.character_states)
    if bad == "target":
        request = request.model_copy(
            update={
                "actor_id": "absent",
                "payload": request.payload.model_copy(update={"target_id": "absent"}),
            }
        )
    elif bad == "effect":
        snapshot = snapshot.model_copy(
            update={
                "effect_states": (
                    effect_state(
                        ActiveEffect(
                            id="next",
                            name="Explicit next modifier",
                            origin="approved:source",
                            target_id=HERO,
                            changes=[],
                        )
                    ),
                )
            }
        )
    elif bad == "condition":
        actors[0] = actors[0].model_copy(update={"conditions": [condition("poisoned")]})
    elif bad == "feature":
        actors[0] = actors[0].model_copy(update={"granted_features": ("indomitable",)})
    elif bad == "source":
        request = request.model_copy(
            update={"payload": request.payload.model_copy(update={"advantage": ("effect",)})}
        )
    else:
        combat, _, _ = request_and_live()
        snapshot = combat.state_snapshot
    if bad != "snapshot":
        snapshot = snapshot.model_copy(update={"character_states": tuple(actors)})
    request = request.model_copy(update={"state_snapshot": snapshot})
    monkeypatch.setattr(RNGState, "restore", lambda *a: pytest.fail("preflight drew RNG"))
    result = execute(request, save_loader())
    assert result.status == ("rejected" if bad == "target" else "unsupported")
    assert result.state_delta is None
    assert result.proposed_events == ()
    assert result.rng_transition is None


@pytest.mark.parametrize("fault", [RuntimeError, asyncio.CancelledError])
def test_post_draw_fault_is_unpublished_and_inputs_unchanged(monkeypatch, fault):
    request, _ = save_case()
    before = deepcopy(request)

    original = evaluation_saves.resolve_snapshot_save

    def fail(state, payload, rng, *, bonus_dice, equipment_bonus, cover, effects=()):
        event = original(
            state,
            payload,
            rng,
            bonus_dice=bonus_dice,
            equipment_bonus=equipment_bonus,
            cover=cover,
            effects=effects,
        )
        assert event.natural == 13
        assert event.roll_total == 20
        raise fault("post-draw save fault")

    monkeypatch.setattr(evaluation_saves, "resolve_snapshot_save", fail)
    with pytest.raises(fault):
        execute(request, save_loader())
    assert request == before


@pytest.mark.parametrize(
    "updates", [{"dc": -1}, {"ability": "luck"}, {"target_id": FOE}, {"dc": True}]
)
def test_strict_save_input_and_actor_identity(updates):
    request, _ = save_case()
    value = request.model_dump()
    value["payload"].update(updates)
    with pytest.raises(ValidationError):
        RuleEvaluationRequest.model_validate(value)


@pytest.mark.parametrize("bad", ["cover", "armor", "ability", "proficiency", "clause", "once"])
def test_complete_dependency_refusal_before_rng(monkeypatch, bad):
    from dnd5e_engine.types.effects import ActiveEffectChange

    request, _ = save_case(conditions=(condition("restrained"),) if bad == "clause" else ())
    loader = save_loader()
    snapshot = request.state_snapshot
    actor = snapshot.character_states[0]
    if bad == "cover":
        grid = snapshot.scene_state.grid.model_copy(update={"cover_cells": {"0,0": "half"}})
        snapshot = snapshot.model_copy(
            update={"scene_state": snapshot.scene_state.model_copy(update={"grid": grid})}
        )
        request = request.model_copy(
            update={
                "payload": request.payload.model_copy(
                    update={"ability": "dex", "requires_cover": True}
                )
            }
        )
    elif bad == "armor":
        actor = actor.model_copy(update={"shield_equipped": True})
    elif bad == "ability":
        actor = actor.model_copy(update={"constitution": 0})
    elif bad == "proficiency":
        actor = actor.model_copy(update={"save_proficiencies": ["luck"]})
    elif bad == "clause":
        altered = loader.get_condition("restrained").model_copy(update={"effects": []})
        loader = MemoryAssetLoader(
            items=[loader.get_item(s) for s in loader.list_slugs("items")],
            conditions=[
                altered if s == "restrained" else loader.get_condition(s)
                for s in loader.list_slugs("conditions")
            ],
        )
        request = request.model_copy(update={"ruleset_binding": ruleset_binding(loader)})
    else:
        effect = ActiveEffect(
            id="one-use",
            name="Once",
            origin="approved:once",
            target_id=HERO,
            changes=[
                ActiveEffectChange(key="flags.save.next_disadvantage", mode="override", value=True)
            ],
        )
        snapshot = snapshot.model_copy(update={"effect_states": (effect_state(effect),)})
    snapshot = snapshot.model_copy(
        update={"character_states": (actor, *snapshot.character_states[1:])}
    )
    request = request.model_copy(update={"state_snapshot": snapshot})
    monkeypatch.setattr(
        RNGState, "restore", lambda *a: pytest.fail("unsupported dependency drew RNG")
    )
    result = execute(request, loader)
    assert result.status == "unsupported"
    assert result.state_delta is None
    assert result.rng_transition is None
    assert result.proposed_events == ()


def test_concurrent_private_rng_and_request_replay(monkeypatch):
    request, _ = save_case()
    loader = save_loader()
    isolate(monkeypatch)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: execute(request, loader), range(8)))
    assert all(r == results[0] for r in results)
    assert results[0].proposed_events[0].roll_total == 20
