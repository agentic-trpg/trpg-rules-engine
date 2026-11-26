"""One target's canonical Hold Person and Poison at the same TurnEnd."""

import pytest
from dnd5e_srd_data.loader import BundledAssetLoader, MemoryAssetLoader

from dnd5e_engine.evaluation_ruleset import ruleset_binding
from dnd5e_engine.events import SaveRolled
from tests.test_stateless_attack import execute
from tests.test_stateless_effect_lifecycle import effect_case
from tests.test_stateless_hold_turn import hold_case


def paired_case(*, poison_first: bool):
    """Combine independently captured canonical graphs without changing their facts."""
    hold_request, _, _, hold_loader = hold_case(seed=0, source_turn=False)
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
