"""Standalone initiative uses only the fixed roster, relevant mechanics and RNG."""

import random
from copy import deepcopy

import pytest
from dnd5e_srd_data import MemoryAssetLoader
from pydantic import ValidationError

from dnd5e_engine.evaluation_effects import effect_state
from dnd5e_engine.evaluation_initiative import (
    CombatInitiativeRequest,
    CombatInitiativeResult,
    evaluate_combat_initiative,
)
from dnd5e_engine.evaluation_rng import RNGState
from dnd5e_engine.evaluation_ruleset import RulesetBindingError, freeze_ruleset, get_default_ruleset
from dnd5e_engine.evaluation_state import ConditionRecord, DeathSaveRecord, InventoryState
from dnd5e_engine.types.effects import ActiveEffect, ActiveEffectChange
from tests.test_stateless_npc_initialization import HERO, NPC, real_case


@pytest.fixture(scope="module")
def base_request():
    init, _, _, _, _, _ = real_case()
    snapshot = init.state_snapshot
    return CombatInitiativeRequest(
        schema_version=init.schema_version,
        session_id=init.session_id,
        command_id="initiative",
        state_snapshot=snapshot.model_copy(update={"combat_setup": None}),
        npc_stat_blocks=snapshot.combat_setup.npc_stat_blocks,
        ruleset_binding=init.ruleset_binding,
        rng_context=init.rng_context,
    )


def roll_with_sheet(request, seed, roster):
    template = request.state_snapshot.character_states[0]
    snapshot = request.state_snapshot.model_copy(
        update={
            "character_states": tuple(
                template.model_copy(update={"entity_id": actor_id, "dexterity": dex})
                for actor_id, dex in roster
            ),
            "inventory_state": InventoryState(entries=()),
        }
    )
    return request.model_copy(
        update={
            "state_snapshot": snapshot,
            "npc_stat_blocks": (),
            "rng_context": request.rng_context.model_copy(
                update={"state": RNGState.capture(random.Random(seed))}
            ),
        }
    )


@pytest.mark.parametrize(
    ("seed", "scores", "ordered_ids", "indices"),
    [
        (2, [30, 29, 29, 9, 21, 9], ("b", "a", "c", "d", "e", "f"), ((1, 0), (0,))),
        (4, [19, 15, 27, 7, 1, 19], ("a", "b", "c", "d", "e", "f"), ((0, 0), (0,))),
    ],
)
def test_ranked_groups_draw_after_all_actors_and_can_produce_different_orders(
    base_request, seed, scores, ordered_ids, indices
):
    # These DEX modifiers make the first three total 12, the next two 11 and
    # the singleton total 9 in each fixed stream. Equal totals do not imply
    # equal DEX, and only the tie selections decide the order within a group.
    roster = list(zip("abcdef", scores, strict=True))
    request = roll_with_sheet(base_request, seed, roster)
    loader = get_default_ruleset()
    result = evaluate_combat_initiative(request, loader=loader)
    assert result == evaluate_combat_initiative(
        roll_with_sheet(base_request, seed, reversed(roster)), loader=loader
    )
    assert result.initiative_ids == ordered_ids
    assert [
        (group.total, group.actor_ids, group.selection_indices) for group in result.tie_groups
    ] == [
        (12, ("a", "b", "c"), indices[0]),
        (11, ("d", "e"), indices[1]),
    ]
    rng = random.Random(seed)
    assert [roll.faces for roll in result.rolls] == [(rng.randint(1, 20),) for _ in roster]
    assert tuple(rng.randrange(size) for size in (3, 2, 2)) == (*indices[0], *indices[1])
    assert result.rng_transition.next_state == RNGState.capture(rng)
    result.verify_request(request, loader=loader)
    assert CombatInitiativeResult.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize("invisible", [True, False])
def test_template_rolls_independently_and_zero_hp_reads_fixed_effects(base_request, invisible):
    loader = get_default_ruleset()
    actor_by_id = {actor.entity_id: actor for actor in base_request.state_snapshot.character_states}
    npc = actor_by_id[NPC].model_copy(update={"dexterity": 20})
    npc2 = NPC + ":2"
    unconscious = ConditionRecord(
        condition="unconscious",
        source_entity_id=NPC,
        scope="session",
        duration_rounds=None,
        save_dc=None,
        applied_round=0,
        exhaustion_level=1,
        source_effect_id=None,
    )
    hero = actor_by_id[HERO].model_copy(
        update={
            "conditions": [unconscious],
            "hp_current": 0,
            "death_saves": DeathSaveRecord(successes=0, failures=0, is_stable=False),
        }
    )
    visible = effect_state(
        ActiveEffect(
            id="effect:invisibility",
            name="Invisible",
            origin="source:spell",
            target_id=HERO,
            statuses={"invisible"},
        )
    )
    advantaged = effect_state(
        ActiveEffect(
            id="effect:initiative",
            name="Initiative edge",
            origin="source:effect",
            target_id=NPC,
            changes=[
                ActiveEffectChange(key="flags.advantage.initiative", mode="override", value=True)
            ],
        )
    )
    disabled = advantaged.model_copy(update={"target_id": npc2, "disabled": True})
    snapshot = base_request.state_snapshot.model_copy(
        update={
            "character_states": (hero, npc, npc.model_copy(update={"entity_id": npc2})),
            "effect_states": ((visible,) if invisible else ()) + (advantaged, disabled),
        }
    )
    (binding,) = base_request.npc_stat_blocks
    request = base_request.model_copy(
        update={
            "state_snapshot": snapshot,
            "npc_stat_blocks": (binding, binding.model_copy(update={"actor_id": npc2})),
        }
    )
    original = deepcopy(request)
    result = evaluate_combat_initiative(request, loader=loader)
    assert request == original
    from_ruleset = loader.get_monster(binding.monster_slug).initiative_modifier
    assert [(roll.actor_id, roll.modifier_source, roll.mode) for roll in result.rolls] == [
        (HERO, "dexterity", "normal" if invisible else "disadvantage"),
        (NPC, "monster:bandit", "advantage"),
        (npc2, "monster:bandit", "normal"),
    ]
    hero_roll, first_npc, second_npc = result.rolls
    assert hero_roll.disadvantage_sources == ("condition:attacker",)
    assert hero_roll.advantage_sources == (("condition:attacker",) if invisible else ())
    assert first_npc.advantage_sources == ("effect",)
    assert second_npc.advantage_sources == ()
    assert first_npc.modifier == second_npc.modifier == from_ruleset != 5
    rng = request.rng_context.state.restore()
    assert hero_roll.faces == tuple(rng.randint(1, 20) for _ in range(1 if invisible else 2))
    assert first_npc.faces == (rng.randint(1, 20), rng.randint(1, 20))
    assert second_npc.faces == (rng.randint(1, 20),)
    assert result.tie_groups == ()
    assert result.rng_transition.next_state == RNGState.capture(rng)


def test_initiative_rejects_forged_origins_without_touching_rng(base_request, monkeypatch):
    request = roll_with_sheet(base_request, 2, [("a", 30), ("b", 1)])
    loader = get_default_ruleset()
    result = evaluate_combat_initiative(request, loader=loader)
    first, second = result.rolls
    forged = CombatInitiativeResult.model_validate(
        result.model_copy(
            update={
                "rolls": (first.model_copy(update={"modifier_source": "monster:bogus"}), second)
            }
        )
    )
    (template,) = base_request.npc_stat_blocks
    bad_template = base_request.model_copy(
        update={
            "npc_stat_blocks": (template.model_copy(update={"monster_slug": "missing-template"}),)
        }
    )
    monkeypatch.setattr(RNGState, "restore", lambda _: pytest.fail("refusal restored RNG"))
    with pytest.raises(ValueError, match="initiative modifier or sources"):
        forged.verify_request(request, loader=loader)
    with pytest.raises(ValueError, match="unavailable"):
        evaluate_combat_initiative(bad_template, loader=loader)
    with pytest.raises(ValidationError, match="does not match its session"):
        evaluate_combat_initiative(
            base_request.model_copy(update={"session_id": "wrong"}), loader=loader
        )
    duplicate = base_request.state_snapshot.model_copy(
        update={"character_states": (base_request.state_snapshot.character_states[0],) * 2}
    )
    with pytest.raises(ValidationError, match="duplicate snapshot actor"):
        evaluate_combat_initiative(
            base_request.model_copy(update={"state_snapshot": duplicate}), loader=loader
        )
    changed = base_request.ruleset_binding.model_copy(
        update={"data_revision": "sha256:" + "0" * 64}
    )
    with pytest.raises(RulesetBindingError):
        evaluate_combat_initiative(
            base_request.model_copy(update={"ruleset_binding": changed}), loader=loader
        )


def test_bound_effect_conditions_require_their_implied_mechanics_before_rng(
    base_request, monkeypatch
):
    canonical = get_default_ruleset()
    unconscious = canonical.get_condition("unconscious")
    effect = effect_state(
        ActiveEffect(
            id="effect:unconscious",
            name="Effect statuses",
            origin="source:fixture",
            target_id=HERO,
            statuses={"unconscious", "incapacitated"},
        )
    )
    snapshot = base_request.state_snapshot.model_copy(update={"effect_states": (effect,)})
    incomplete = freeze_ruleset(MemoryAssetLoader(conditions=(unconscious,)))
    complete = freeze_ruleset(
        MemoryAssetLoader(
            conditions=(
                unconscious,
                canonical.get_condition("incapacitated"),
                canonical.get_condition("prone"),
            )
        )
    )
    request = base_request.model_copy(
        update={
            "state_snapshot": snapshot,
            "npc_stat_blocks": (),
            "ruleset_binding": complete.binding,
        }
    )
    result = evaluate_combat_initiative(request, loader=complete)
    assert result.rolls[0].actor_id == HERO
    assert result.rolls[0].disadvantage_sources == ("condition:attacker",)
    monkeypatch.setattr(
        RNGState, "restore", lambda _: pytest.fail("missing condition restored RNG")
    )
    with pytest.raises(ValueError, match="initiative condition incapacitated is unavailable"):
        evaluate_combat_initiative(
            request.model_copy(update={"ruleset_binding": incomplete.binding}), loader=incomplete
        )


def test_bound_exhaustion_adjusts_total_before_ties_with_a_separate_modifier(base_request):
    loader = get_default_ruleset()
    request = roll_with_sheet(base_request, 0, [("a", 10), ("b", 1)])
    plain = evaluate_combat_initiative(request, loader=loader)
    condition = ConditionRecord(
        condition="exhaustion",
        source_entity_id="implied:event",
        scope="session",
        duration_rounds=None,
        save_dc=None,
        applied_round=0,
        exhaustion_level=2,
        source_effect_id=None,
    )
    snapshot = request.state_snapshot
    first, second = snapshot.character_states
    tired = first.model_copy(update={"conditions": [condition]})
    snapshot = snapshot.model_copy(update={"character_states": (tired, second)})
    request = request.model_copy(update={"state_snapshot": snapshot})

    penalized = evaluate_combat_initiative(request, loader=loader)
    result = penalized.rolls[0]
    assert result.faces == plain.rolls[0].faces == (13,)
    assert result.modifier == plain.rolls[0].modifier == 0
    assert result.modifier_source == "dexterity"
    assert result.exhaustion_penalty == -4
    assert result.total == plain.rolls[0].total - 4 == penalized.rolls[1].total == 9
    assert not plain.tie_groups
    assert penalized.tie_groups[0].actor_ids == ("a", "b")
    assert penalized.rng_transition != plain.rng_transition
    penalized.verify_request(request, loader=loader)
    with pytest.raises(ValueError, match="initiative modifier or sources"):
        plain.verify_request(request, loader=loader)


@pytest.mark.parametrize(
    ("statuses", "changes", "error"),
    [
        ({"exhaustion"}, [], "Exhaustion requires a fixed positive level"),
        (
            set(),
            [ActiveEffectChange(key="d20_test.penalty_per_level", mode="override", value=2)],
            "unsupported numeric D20 penalty source",
        ),
    ],
)
def test_unresolved_numeric_sources_refuse_before_initiative_draw(
    base_request, monkeypatch, statuses, changes, error
):
    loader = get_default_ruleset()
    snapshot = base_request.state_snapshot
    effect = effect_state(
        ActiveEffect(
            id="effect:unresolved-numeric-source",
            name="Unresolved numeric source",
            origin="source:fixture",
            target_id=HERO,
            statuses=statuses,
            changes=changes,
        )
    )
    request = base_request.model_copy(
        update={"state_snapshot": snapshot.model_copy(update={"effect_states": (effect,)})}
    )
    monkeypatch.setattr(
        RNGState, "restore", lambda _: pytest.fail("unresolved source restored RNG")
    )
    with pytest.raises(ValueError, match=error):
        evaluate_combat_initiative(request, loader=loader)
