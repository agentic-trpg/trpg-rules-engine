"""RUO-121 effect-field admission at the typed rule boundary."""

import pytest
from dnd5e_srd_data.loader import BundledAssetLoader

from dnd5e_engine.evaluation_ability_effects import ABILITY_KEYS, project_ability_scores
from dnd5e_engine.evaluation_aid import aid_profile
from dnd5e_engine.evaluation_effects import effect_state
from dnd5e_engine.evaluation_temp_hp import TempHPGrantRequest, decide_temp_hp_grant
from dnd5e_engine.evaluation_timed_spells import validate_elapsed_spell_shape


def test_zero_change_effect_keeps_its_valid_instance_and_duration():
    """An empty modifier list is a valid captured effect, not a missing effect."""
    spell = BundledAssetLoader().get_spell("aid")
    assert spell is not None
    _, active = aid_profile(spell, level=2, target_id="target", caster_id="caster")
    empty = effect_state(active).model_copy(update={"changes": []})
    validate_elapsed_spell_shape(empty)
    with pytest.raises(ValueError, match="enabled elapsed-time"):
        validate_elapsed_spell_shape(empty.model_copy(update={"disabled": True}))


@pytest.mark.parametrize("code,field", ABILITY_KEYS.items())
def test_each_ability_uses_its_own_effect_key(code, field):
    spell = BundledAssetLoader().get_spell("aid")
    assert spell is not None
    _, active = aid_profile(spell, level=2, target_id="target", caster_id="caster")
    template = effect_state(active)
    change = template.changes[0].model_copy(
        update={"key": f"system.abilities.{code}.value", "mode": "add", "value": "2"}
    )
    effect = template.model_copy(update={"changes": [change]})
    base = dict.fromkeys(ABILITY_KEYS.values(), 10)
    assert project_ability_scores(base, [effect], "target") == {**base, field: 12}
    assert project_ability_scores(base, [effect], "other") == base


def test_one_effect_changes_two_abilities_in_priority_order():
    spell = BundledAssetLoader().get_spell("aid")
    assert spell is not None
    _, active = aid_profile(spell, level=2, target_id="target", caster_id="caster")
    template = effect_state(active)
    first = template.changes[0].model_copy(
        update={"key": "system.abilities.str.value", "mode": "add", "value": "2", "priority": 10}
    )
    cap = first.model_copy(update={"mode": "downgrade", "value": "20", "priority": 20})
    wisdom = first.model_copy(
        update={"key": "system.abilities.wis.value", "mode": "upgrade", "value": "17"}
    )
    effect = template.model_copy(update={"changes": [first, cap, wisdom]})
    base = dict.fromkeys(ABILITY_KEYS.values(), 10)
    base["strength"] = 19
    assert project_ability_scores(base, [effect], "target") == {
        **base,
        "strength": 20,
        "wisdom": 17,
    }


def test_temp_hp_grant_requires_explicit_choice_and_retains_exact_source():
    first = TempHPGrantRequest(
        target_id="target",
        effect_instance_id="effect.new",
        amount=8,
        expected_balance=0,
        expected_source=None,
        choice=None,
    )
    granted = decide_temp_hp_grant(first)
    assert (granted.status, granted.balance, granted.source) == ("accepted", 8, "effect.new")
    overlapping = first.model_copy(
        update={
            "effect_instance_id": "effect.other",
            "amount": 12,
            "expected_balance": 5,
            "expected_source": "effect.new",
        }
    )
    pending = decide_temp_hp_grant(overlapping)
    assert (pending.status, pending.balance, pending.source) == ("needs_choice", None, None)
    kept = decide_temp_hp_grant(overlapping.model_copy(update={"choice": "keep"}))
    assert (kept.balance, kept.source) == (5, "effect.new")
    replaced = decide_temp_hp_grant(overlapping.model_copy(update={"choice": "replace"}))
    assert (replaced.balance, replaced.source) == (12, "effect.other")
    equal = decide_temp_hp_grant(overlapping.model_copy(update={"amount": 5, "choice": "replace"}))
    assert (equal.balance, equal.source) == (5, "effect.other")
    zero = decide_temp_hp_grant(overlapping.model_copy(update={"amount": 0, "choice": None}))
    assert (zero.status, zero.balance, zero.source) == ("accepted", 5, "effect.new")
    zero_replacement = decide_temp_hp_grant(
        overlapping.model_copy(update={"amount": 0, "choice": "replace"})
    )
    assert (zero_replacement.balance, zero_replacement.source) == (5, "effect.new")
