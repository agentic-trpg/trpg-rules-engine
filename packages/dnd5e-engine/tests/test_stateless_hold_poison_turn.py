"""Canonical Hold Person and Poison graphs through public ordered TurnEnd evaluation."""

from copy import deepcopy
from dataclasses import replace

import pytest
from dnd5e_srd_data.loader import BundledAssetLoader, MemoryAssetLoader

from dnd5e_engine import evaluation_effect_turn
from dnd5e_engine.activities.effects import bind_effect_lifecycle, passive_effect_to_active_effect
from dnd5e_engine.effect_lifecycle import (
    OngoingEffectLifecycle,
    conditions_after_effect_application,
)
from dnd5e_engine.evaluation_contracts import CombatIntentPayload
from dnd5e_engine.evaluation_delta import EffectLifecycleUpdate
from dnd5e_engine.evaluation_effects import effect_state
from dnd5e_engine.evaluation_rng import RNGState
from dnd5e_engine.evaluation_ruleset import ruleset_binding
from dnd5e_engine.evaluation_state import ConditionLink, ConditionRecord, LifecycleRecord
from dnd5e_engine.events import ConditionRemoved, EffectExpired, SaveRolled
from tests.evaluation_support import FOE, HERO
from tests.test_stateless_attack import execute, next_request
from tests.test_stateless_attack_concentration import ATTACKER
from tests.test_stateless_effect_lifecycle import effect_case
from tests.test_stateless_hold_turn import apply_hold, hold_case


def paired_case(*, poison_first: bool, seed: int = 0, multi: bool = False, hold: bool = True):
    """Combine independently captured canonical graphs without changing their facts."""
    hold_request, _, _, hold_loader = hold_case(seed=seed, source_turn=False, multi=multi)
    poison_request, _, _, _ = effect_case(npc=False, seed=0)
    base = hold_request.state_snapshot
    poison = poison_request.state_snapshot
    (poison_effect,) = poison.effect_states
    assert any(e.target_id == poison_effect.target_id for e in base.effect_states)
    hold_effects = base.effect_states if hold else ()
    effects = (poison_effect, *hold_effects) if poison_first else (*hold_effects, poison_effect)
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
                actor.model_copy(
                    update={
                        "conditions": [
                            *(actor.conditions if hold else []),
                            *(
                                [target_condition]
                                if actor.entity_id == hold_request.actor_id
                                else []
                            ),
                        ],
                        "concentration_effect_id": actor.concentration_effect_id if hold else None,
                    }
                )
                for actor in base.character_states
            ),
            "combat_state": base.combat_state.model_copy(
                update={
                    "concentration_chain": base.combat_state.concentration_chain if hold else {},
                    "concentration_rounds_remaining": (
                        base.combat_state.concentration_rounds_remaining if hold else {}
                    ),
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


def add_poison(request, loader, *, source, target, dc):
    """Add a separately bound definition, clock, lineage and implied condition."""
    snapshot = request.state_snapshot
    state = snapshot.combat_state
    actor = next(actor for actor in snapshot.character_states if actor.entity_id == target)
    feature = loader.get_feature("cunning-strike")
    activity_id = evaluation_effect_turn.POISON_ACTIVITY
    (binding,) = feature.attack_riders[activity_id].effects
    definition = next(p for p in feature.passive_effects if p.id == binding.effect_id)
    effect = effect_state(
        bind_effect_lifecycle(
            passive_effect_to_active_effect(definition, target_id=target, caster_id=source),
            binding.lifecycle,
            source_id=source,
            source_kind="feature",
            source_slug="cunning-strike",
            activity_id=activity_id,
            save_ability="con",
            save_dc=dc,
        )
    )
    identity = (target, effect.id, effect.origin)
    clock = OngoingEffectLifecycle.from_application(
        identity, effect.lifecycle, state.turn_serial, state.round_number
    )
    conditions, _ = conditions_after_effect_application(
        actor.conditions, effect.id, effect.statuses
    )
    records = [ConditionRecord.model_validate(c.model_dump()) for c in conditions]
    after = snapshot.model_copy(
        update={
            "effect_states": (*snapshot.effect_states, effect),
            "character_states": tuple(
                a.model_copy(update={"conditions": records}) if a.entity_id == target else a
                for a in snapshot.character_states
            ),
            "combat_state": state.model_copy(
                update={
                    "effect_lifecycles": (
                        *state.effect_lifecycles,
                        LifecycleRecord(identity=identity, state=clock),
                    ),
                    "conditions_by_effect": (
                        *state.conditions_by_effect,
                        ConditionLink(identity=identity, statuses=["poisoned"]),
                    ),
                }
            ),
        }
    )
    return request.model_copy(update={"state_snapshot": after})


@pytest.mark.parametrize("both_expire", [False, True])
def test_poison_roster_preserves_shared_condition_until_final_origin_expires(both_expire):
    request, loader = paired_case(poison_first=True, seed=5, hold=False)
    request = add_poison(request, loader, source=ATTACKER, target=HERO, dc=8 if both_expire else 17)
    request = add_poison(request, loader, source=HERO, target=ATTACKER, dc=17)
    before = request.state_snapshot
    first, second, other = before.effect_states
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    assert result == execute(request, loader)
    saves = [e for e in result.proposed_events if isinstance(e, SaveRolled)]
    assert [(e.target_id, e.dc, e.succeeded) for e in saves] == [
        (HERO, 17, True),
        (HERO, 8 if both_expire else 17, both_expire),
    ]
    outcomes = [
        event
        for event in result.proposed_events
        if isinstance(event, (EffectExpired, ConditionRemoved))
    ]
    assert [event.origin for event in outcomes if isinstance(event, EffectExpired)] == (
        [first.origin, second.origin] if both_expire else [first.origin]
    )
    assert [event.condition for event in outcomes if isinstance(event, ConditionRemoved)] == (
        ["poisoned"] if both_expire else []
    )
    if both_expire:
        assert isinstance(outcomes[-1], ConditionRemoved)
    updates = [op for op in result.state_delta.operations if isinstance(op, EffectLifecycleUpdate)]
    assert [u.expected_effect for u in updates] == [first, second]
    after = apply_hold(before, result)
    assert after.effect_states == ((other,) if both_expire else (second, other))
    assert {actor.entity_id for actor in after.character_states if actor.conditions} == (
        {ATTACKER} if both_expire else {HERO, ATTACKER}
    )


@pytest.mark.parametrize("poison_first", [False, True])
def test_ordered_mixed_roster_keeps_other_hold_target_and_poison_origin(poison_first):
    request, loader = paired_case(poison_first=poison_first, seed=5, multi=True)
    request = add_poison(request, loader, source=ATTACKER, target=HERO, dc=17)
    before = request.state_snapshot
    result = execute(request, loader)
    assert result.status == "accepted", result.error
    saves = [e for e in result.proposed_events if isinstance(e, SaveRolled)]
    assert [(e.target_id, e.ability, e.succeeded) for e in saves] == [
        (HERO, "con" if poison_first else "wis", True),
        (HERO, "wis" if poison_first else "con", False),
        (HERO, "con", False),
    ]
    updates = [op for op in result.state_delta.operations if isinstance(op, EffectLifecycleUpdate)]
    assert [op.expected_effect for op in updates] == [
        effect for effect in before.effect_states if effect.target_id == HERO
    ]
    after = apply_hold(before, result)
    assert after.effect_states == tuple(
        effect
        for effect in before.effect_states
        if (effect.target_id, effect.id, effect.origin) != updates[0].identity
    )
    assert any(identity[0] == ATTACKER for identity in after.combat_state.concentration_chain[FOE])


@pytest.mark.parametrize("invalid", ["duplicate_clock", "unreviewed_activity"])
def test_mixed_roster_rejects_invalid_sibling_before_rng(monkeypatch, invalid):
    request, loader = paired_case(poison_first=True, seed=5, multi=True)
    request = add_poison(request, loader, source=ATTACKER, target=HERO, dc=17)
    snapshot = request.state_snapshot
    state = snapshot.combat_state
    effects = snapshot.effect_states
    if invalid == "duplicate_clock":
        state = state.model_copy(
            update={"effect_lifecycles": (*state.effect_lifecycles, state.effect_lifecycles[-1])}
        )
    else:
        last = effects[-1]
        application = last.lifecycle.model_copy(update={"activity_id": "unreviewed"})
        effects = (*effects[:-1], last.model_copy(update={"lifecycle": application}))
        record = state.effect_lifecycles[-1]
        state = state.model_copy(
            update={
                "effect_lifecycles": (
                    *state.effect_lifecycles[:-1],
                    record.model_copy(
                        update={"state": replace(record.state, application=application)}
                    ),
                )
            }
        )
    request = request.model_copy(
        update={
            "state_snapshot": snapshot.model_copy(
                update={"combat_state": state, "effect_states": effects}
            )
        }
    )
    monkeypatch.setattr(
        RNGState, "restore", lambda self: pytest.fail("RNG restored before refusal")
    )
    result = execute(request, loader)
    assert result.status == "unsupported", result.error
    assert not result.proposed_events
    assert result.state_delta is None
    assert result.rng_transition is None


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
