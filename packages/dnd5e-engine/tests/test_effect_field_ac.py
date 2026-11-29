"""Current AC from fixed base, bound armor and typed ongoing effects."""

import pytest
from dnd5e_srd_data import BundledAssetLoader

from dnd5e_engine.evaluation_aid import aid_profile
from dnd5e_engine.evaluation_effects import effect_state
from dnd5e_engine.evaluation_field_ac import current_armor_class
from dnd5e_engine.rules.character import armor_class
from dnd5e_engine.rules.dice import ability_modifier


@pytest.mark.parametrize(
    ("slug", "base_dexterity", "expected_delta"),
    [
        (None, 18, 1),
        ("leather", 18, 1),
        ("chain-shirt", 18, 0),
        ("chain-mail", 18, 0),
    ],
)
def test_dexterity_change_uses_actual_bound_armor_formula(slug, base_dexterity, expected_delta):
    """Unarmored/light use Dex, medium caps it and heavy ignores it."""
    loader = BundledAssetLoader()
    body = loader.get_item(slug) if slug else None
    base_ac = armor_class(
        "default",
        {"dexterity": ability_modifier(base_dexterity)},
        body_armor=body,
        body_armor_bonus=body.magical_bonus if body else 0,
        shield_bonus=0,
    )
    spell = loader.get_spell("aid")
    _, active = aid_profile(spell, level=2, target_id="target", caster_id="caster")
    template = effect_state(active)
    dex = template.changes[0].model_copy(
        update={"key": "system.abilities.dex.value", "mode": "add", "value": "2"}
    )
    effect = template.model_copy(update={"changes": [dex]})
    base = {
        "ac": base_ac,
        "strength": 10,
        "dexterity": base_dexterity,
        "constitution": 10,
        "intelligence": 10,
        "wisdom": 10,
        "charisma": 10,
    }
    assert (
        current_armor_class(base, (effect,), "target", body_armor=body, shield=None)
        == base_ac + expected_delta
    )
    assert current_armor_class(base, (effect,), "other", body_armor=body, shield=None) == base_ac
    with pytest.raises(ValueError, match="base Armor Class"):
        current_armor_class(
            {**base, "ac": base_ac + 1}, (effect,), "target", body_armor=body, shield=None
        )
