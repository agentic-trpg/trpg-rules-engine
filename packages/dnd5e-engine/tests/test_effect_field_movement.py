"""Per-mode movement projection from fixed typed effect instances."""

import pytest
from dnd5e_srd_data import BundledAssetLoader

from dnd5e_engine.activities.passive_stats import CombatantMovementModes
from dnd5e_engine.evaluation_aid import aid_profile
from dnd5e_engine.evaluation_effects import effect_state
from dnd5e_engine.evaluation_field_movement import current_speeds


@pytest.mark.parametrize("mode", ["walk", "climb", "swim", "fly", "burrow"])
def test_each_movement_mode_keeps_independent_base_and_condition_lock(mode):
    """Only the selected speed changes; an immobilizing condition still wins."""
    spell = BundledAssetLoader().get_spell("aid")
    _, active = aid_profile(spell, level=2, target_id="target", caster_id="caster")
    template = effect_state(active)
    change = template.changes[0].model_copy(
        update={"key": f"system.attributes.movement.{mode}", "mode": "add", "value": "10"}
    )
    effect = template.model_copy(update={"changes": [change]})
    base = CombatantMovementModes(climb=20, swim=15, fly=40, burrow=5)
    before = current_speeds(30, base, (), "target")
    active = current_speeds(30, base, (effect,), "target")
    assert getattr(active, mode) == getattr(before, mode) + 10
    assert all(
        getattr(active, other) == getattr(before, other)
        for other in ("walk", "climb", "swim", "fly", "burrow")
        if other != mode
    )
    assert current_speeds(30, base, (effect,), "other") == before
    locked = current_speeds(30, base, (effect,), "target", condition_names=("grappled",))
    assert all(getattr(locked, field) == 0 for field in ("walk", "climb", "swim", "fly", "burrow"))
