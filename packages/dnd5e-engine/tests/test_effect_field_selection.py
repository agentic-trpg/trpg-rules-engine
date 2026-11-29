"""Equivalent elapsed casts select one current contribution without losing identity."""

import pytest
from dnd5e_srd_data import BundledAssetLoader

from dnd5e_engine.evaluation_aid import aid_profile
from dnd5e_engine.evaluation_effects import effect_state
from dnd5e_engine.evaluation_field_selection import selected_field_effects


def test_equal_latest_keeps_unrelated_source_and_refuses_unranked_change():
    """Only a comparable same-class target source is suppressed."""
    spell = BundledAssetLoader().get_spell("aid")
    _, active = aid_profile(spell, level=2, target_id="target", caster_id="caster")
    original = effect_state(active)
    first = original.model_copy(
        update={"id": "effect:equal", "origin": "cast:equal:caster", "effect_instance_id": "one"}
    )
    second = first.model_copy(update={"effect_instance_id": "two"})
    unrelated = first.model_copy(update={"target_id": "other", "effect_instance_id": "three"})
    assert selected_field_effects(()) == ()
    assert selected_field_effects((first,)) == (first,)
    assert selected_field_effects((first, unrelated, second)) == (unrelated, second)
    changed = second.model_copy(
        update={"changes": [second.changes[0].model_copy(update={"value": "7"})]}
    )
    with pytest.raises(ValueError, match="potency is not bound"):
        selected_field_effects((first, changed))
