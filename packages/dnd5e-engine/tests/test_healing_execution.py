"""Validate bound healing steps, exact missing facts, and their shared execution."""

from random import Random

import pytest
from pydantic import ValidationError

from dnd5e_engine.activities.heal import HealingModifiers
from dnd5e_engine.evaluation_delta import ConditionsUpdate, DeathStateUpdate
from dnd5e_engine.evaluation_healing_execution import (
    HealingFactNeed,
    HealingFacts,
    PreparedHealing,
    prepare_healing_execution,
)
from dnd5e_engine.evaluation_healing_rule import HealingExecutionRule, bundled_healing_execution
from dnd5e_engine.evaluation_state import ConditionRecord, DeathSaveRecord
from tests.evaluation_support import FOE, HERO
from tests.test_stateless_attack import execute
from tests.test_stateless_spell_feature import apply_healing, healing_case


@pytest.mark.parametrize(
    ("path", "bad_value"),
    [
        (("entry",), "missing"),
        (("steps", "roll_healing", "type"), "unregistered"),
        (("steps", "roll_healing", "next"), "missing"),
        (("steps", "roll_healing", "args", "count", "type"), "unregistered"),
        (("steps", "roll_healing", "args", "count", "args", "base"), 0),
        (("steps", "roll_healing", "args", "sides"), True),
        (("steps", "heal_target", "args", "amount", "ref"), "results.missing.amount"),
        (("steps", "heal_target", "args", "target_id", "ref"), "input.caster_id"),
    ],
)
def test_invalid_recipe_is_rejected_before_an_execution_exists(path, bad_value):
    rule = bundled_healing_execution().model_dump()
    part = rule
    for field in path[:-1]:
        part = part[field]
    part[path[-1]] = bad_value
    with pytest.raises(ValidationError):
        HealingExecutionRule.model_validate(rule)


def test_precise_missing_fact_is_resolved_before_roll():
    """Complete only the unknown healing-source fact, then roll the prepared rule once."""
    request, _, _, _ = healing_case()
    target = request.state_snapshot.character_states[1]
    rule = bundled_healing_execution()
    rng = Random(0)
    before = rng.getstate()
    missing = prepare_healing_execution(rule, HERO, FOE, 2, HealingFacts(3, None, target))
    assert missing == (HealingFactNeed("healing_sources", HERO, FOE),)
    assert rng.getstate() == before
    prepared = prepare_healing_execution(
        rule, HERO, FOE, 2, HealingFacts(3, HealingModifiers(), target)
    )
    assert isinstance(prepared, PreparedHealing)
    outcome = prepared.execute(rng)
    assert outcome.event is not None
    assert outcome.event.roll_detail is not None
    assert len(outcome.event.roll_detail.dice) == 4
    control = Random(0)
    faces = [control.randint(1, 8) for _ in range(4)]
    assert [die.face for die in outcome.event.roll_detail.dice] == faces
    assert outcome.event.amount == sum(faces) + 3
    assert rng.getstate() == control.getstate()


def _downed_character(target):
    """Author the established living Character knockout and prone facts."""
    unconscious = ConditionRecord.model_validate(
        {
            "condition": "unconscious",
            "source_entity_id": "implied:event",
            "scope": "combat",
            "duration_rounds": None,
            "save_dc": None,
            "applied_round": 0,
            "exhaustion_level": 1,
            "source_effect_id": None,
        }
    )
    prone = unconscious.model_copy(update={"condition": "prone"})
    return target.model_copy(
        update={
            "entity_type": "Character",
            "hp_current": 0,
            "death_saves": DeathSaveRecord(successes=1, failures=2, is_stable=False),
            "conditions": [unconscious, prone],
            "movement_remaining": 0,
        }
    )


def test_maximum_healing_with_fixed_life_facts_uses_no_random_draw():
    """A verified maximization fact maximizes four dice and clears only downed state."""
    request, _, _, _ = healing_case()
    target = _downed_character(request.state_snapshot.character_states[1])
    prepared = prepare_healing_execution(
        bundled_healing_execution(),
        HERO,
        FOE,
        2,
        HealingFacts(3, HealingModifiers(maximize_dice=True), target),
    )
    assert isinstance(prepared, PreparedHealing)
    rng = Random(0)
    before = rng.getstate()
    outcome = prepared.execute(rng)
    assert rng.getstate() == before
    assert outcome.event is not None
    assert outcome.event.amount == 4 * 8 + 3
    assert outcome.event.roll_detail is None
    assert outcome.resulting_hp == min(target.hp_max, 35)
    reset, removed = outcome.life_changes
    assert isinstance(reset, DeathStateUpdate)
    assert reset.value.death_saves == DeathSaveRecord(successes=0, failures=0, is_stable=False)
    assert isinstance(removed, ConditionsUpdate)
    assert removed.value == (target.conditions[1],)


def test_combat_evaluation_recovers_living_downed_character():
    """The actual RE combat invocation consumes the same registered recovery step."""
    request, loader, _, _ = healing_case()
    before = request.state_snapshot
    caster, recipient = before.character_states
    recipient = _downed_character(recipient)
    before = before.model_copy(update={"character_states": (caster, recipient)})
    result = execute(request.model_copy(update={"state_snapshot": before}), loader)
    assert result.status == "accepted", result.error
    assert [event.type for event in result.proposed_events] == [
        "intent_submitted",
        "spell_cast",
        "healing_applied",
        "condition_removed",
    ]
    after = apply_healing(before, result)
    healed = after.character_states[1]
    assert healed.hp_current == 17
    assert healed.is_alive
    assert healed.conditions == [recipient.conditions[1]]
    assert healed.death_saves == DeathSaveRecord(successes=0, failures=0, is_stable=False)
