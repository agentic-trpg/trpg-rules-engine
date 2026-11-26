"""One target's canonical Hold Person and Poison at the same TurnEnd."""

from copy import deepcopy
from dataclasses import replace

import pytest
from dnd5e_srd_data.loader import BundledAssetLoader, MemoryAssetLoader

from dnd5e_engine import evaluation_effect_turn
from dnd5e_engine.evaluation_contracts import CombatIntentPayload
from dnd5e_engine.evaluation_delta import EffectLifecycleUpdate
from dnd5e_engine.evaluation_rng import RNGState
from dnd5e_engine.evaluation_ruleset import ruleset_binding
from dnd5e_engine.events import SaveRolled
from tests.test_stateless_attack import execute, next_request
from tests.test_stateless_effect_lifecycle import effect_case
from tests.test_stateless_hold_turn import apply_hold, hold_case


def paired_case(*, poison_first: bool, seed: int = 0):
    """Combine independently captured canonical graphs without changing their facts."""
    hold_request, _, _, hold_loader = hold_case(seed=seed, source_turn=False)
    poison_request, _, _, _ = effect_case(npc=False, seed=0)
    base = hold_request.state_snapshot
    poison = poison_request.state_snapshot
    (hold_effect,) = base.effect_states
    (poison_effect,) = poison.effect_states
    assert hold_effect.target_id == poison_effect.target_id == hold_request.actor_id
    effects = (poison_effect, hold_effect) if poison_first else (hold_effect, poison_effect)
    clocks = {
        (r.identity[0], r.identity[1], r.identity[2]): r
        for r in (*base.combat_state.effect_lifecycles, *poison.combat_state.effect_lifecycles)
    }
    links = {
        (r.identity[0], r.identity[1], r.identity[2]): r
        for r in (
            *base.combat_state.conditions_by_effect,
            *poison.combat_state.conditions_by_effect,
        )
    }
    target_condition = next(
        a.conditions[0] for a in poison.character_states if a.entity_id == hold_request.actor_id
    )
    snapshot = base.model_copy(
        update={
            "effect_states": effects,
            "character_states": tuple(
                actor.model_copy(update={"conditions": [*actor.conditions, target_condition]})
                if actor.entity_id == hold_request.actor_id
                else actor
                for actor in base.character_states
            ),
            "combat_state": base.combat_state.model_copy(
                update={
                    "effect_lifecycles": tuple(
                        clocks[(e.target_id, e.id, e.origin)] for e in effects
                    ),
                    "conditions_by_effect": tuple(
                        links[(e.target_id, e.id, e.origin)] for e in effects
                    ),
                }
            ),
        }
    )
    canonical = BundledAssetLoader()
    loader = MemoryAssetLoader(
        items=[hold_loader.get_item(s) for s in hold_loader.list_slugs("items")],
        spells=[hold_loader.get_spell(s) for s in hold_loader.list_slugs("spells")],
        classes=[hold_loader.get_class(s) for s in hold_loader.list_slugs("classes")],
        subclasses=[hold_loader.get_subclass(s) for s in hold_loader.list_slugs("subclasses")],
        features=[
            *(hold_loader.get_feature(s) for s in hold_loader.list_slugs("features")),
            canonical.get_feature("cunning-strike"),
        ],
        conditions=[canonical.get_condition("paralyzed"), canonical.get_condition("poisoned")],
    )
    return hold_request.model_copy(
        update={"state_snapshot": snapshot, "ruleset_binding": ruleset_binding(loader)}
    ), loader


@pytest.mark.parametrize("poison_first", [False, True])
def test_paired_end_saves_use_fixed_effect_order(poison_first):
    request, loader = paired_case(poison_first=poison_first)
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    saves = [e for e in result.proposed_events if isinstance(e, SaveRolled)]
    assert [e.ability for e in saves] == (["con", "wis"] if poison_first else ["wis", "con"])
    lifecycle = [
        op for op in result.state_delta.operations if isinstance(op, EffectLifecycleUpdate)
    ]
    expected = [
        (effect.target_id, effect.id, effect.origin)
        for effect in request.state_snapshot.effect_states
    ]
    assert [op.identity for op in lifecycle] == expected


@pytest.mark.parametrize("poison_first", [False, True])
def test_second_save_reads_candidate_after_first_expiry(monkeypatch, poison_first):
    """Observe the actual save resolver at the second ordered list entry."""
    request, loader = paired_case(poison_first=poison_first, seed=5)
    before = request.state_snapshot
    observed = []
    real_resolve = evaluation_effect_turn.resolve_snapshot_save

    def observing_resolve(actor, payload, rng):
        observed.append(tuple(c.source_effect_id for c in actor.conditions))
        return real_resolve(actor, payload, rng)

    monkeypatch.setattr(evaluation_effect_turn, "resolve_snapshot_save", observing_resolve)
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    saves = [e for e in result.proposed_events if isinstance(e, SaveRolled)]
    assert len(saves) == len(observed) == 2
    assert saves[0].succeeded
    first, second = before.effect_states
    assert first.id in observed[0]
    assert second.id in observed[0]
    assert first.id not in observed[1]
    assert second.id in observed[1]


def test_hold_expiry_leaves_poison_for_next_public_pass():
    """A canonical Wizard remains admitted after Hold's chain has ended."""
    request, loader = paired_case(poison_first=False, seed=5)
    first = execute(request, loader)
    assert first.status == "accepted", first.error
    assert [e.succeeded for e in first.proposed_events if isinstance(e, SaveRolled)] == [
        True,
        False,
    ]
    after = apply_hold(request.state_snapshot, first)
    assert len(after.effect_states) == 1
    assert after.effect_states[0].lifecycle.source_slug == "cunning-strike"
    assert not after.combat_state.concentration_chain
    next_actor = after.combat_state.initiative_ids[after.combat_state.current_turn_index]
    continuation = next_request(
        request,
        first,
        after,
        command_id=f"{request.command_id}:next",
        payload=CombatIntentPayload(intent_type="pass"),
    ).model_copy(update={"actor_id": next_actor})
    second = execute(continuation, loader)
    assert second.status == "accepted", second.error


@pytest.mark.parametrize("case", ["poison_source", "clock", "condition", "immunity", "dying"])
def test_paired_end_refuses_unbound_facts_before_rng(monkeypatch, case):
    """The paired slice keeps each existing source, clock and attachment guard."""
    request, loader = paired_case(poison_first=False)
    snapshot = request.state_snapshot
    poison = snapshot.effect_states[1]
    effects = snapshot.effect_states
    combat = snapshot.combat_state
    actors = list(snapshot.character_states)
    target_index = next(i for i, a in enumerate(actors) if a.entity_id == poison.target_id)
    if case == "poison_source":
        assert poison.lifecycle is not None
        changed = poison.model_copy(
            update={"lifecycle": poison.lifecycle.model_copy(update={"source_id": "missing"})}
        )
        effects = (effects[0], changed)
    elif case == "clock":
        clock = combat.effect_lifecycles[1]
        combat = combat.model_copy(
            update={
                "effect_lifecycles": (
                    combat.effect_lifecycles[0],
                    clock.model_copy(update={"state": replace(clock.state, applied_round=0)}),
                )
            }
        )
    elif case in {"condition", "immunity"}:
        target = actors[target_index]
        if case == "condition":
            changed = target.conditions[1].model_copy(update={"source_effect_id": "other"})
            actors[target_index] = target.model_copy(
                update={"conditions": [target.conditions[0], changed]}
            )
        else:
            actors[target_index] = target.model_copy(
                update={"condition_immunities": [*target.condition_immunities, "poisoned"]}
            )
    else:
        target = actors[target_index]
        actors[target_index] = target.model_copy(update={"hp_current": 0})
    request = request.model_copy(
        update={
            "state_snapshot": snapshot.model_copy(
                update={
                    "effect_states": effects,
                    "combat_state": combat,
                    "character_states": tuple(actors),
                }
            )
        }
    )
    original = deepcopy(request)
    monkeypatch.setattr(
        RNGState, "restore", lambda self: pytest.fail("RNG restored before refusal")
    )
    result = execute(request, loader)
    assert result.status == "unsupported", result.error
    assert result.state_delta is None
    assert not result.proposed_events
    assert result.rng_transition is None
    assert request == original
