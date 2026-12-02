"""Exercise a test-only bound elapsed spell rule and its combat duration arithmetic."""

from pathlib import Path

import pytest
from dnd5e_srd_data import BundledAssetLoader, MemoryAssetLoader

from dnd5e_engine.evaluation_duration_clock import CombatDurationClock, convert_elapsed_duration
from dnd5e_engine.evaluation_ruleset import (
    FixedSpellDuration,
    RulesetBindingError,
    RulesetOverlay,
    SpellDurationOverlay,
    SpellTurnClock,
    TurnClockPhase,
    freeze_ruleset,
    get_default_ruleset,
)

IDENTITY = ("target", "effect:longstrider", "cast:longstrider:source")


@pytest.fixture(scope="module")
def reviewed_longstrider_loader():
    spell = BundledAssetLoader().get_spell("longstrider")
    assert spell is not None
    return MemoryAssetLoader(spells=[spell])


def overlay_for(clock: SpellTurnClock) -> RulesetOverlay:
    return RulesetOverlay(
        schema_version="ruleset-overlay/1",
        overlay_id="test-turn-clock",
        revision="1",
        base_ruleset_id="dnd-2024-srd-5.2.1",
        spell_durations=SpellDurationOverlay(
            applies_to=("longstrider",),
            default="canonical",
        ),
        spell_turn_clocks={"longstrider": clock},
    )


def test_omitting_conversion_preserves_existing_data_revisions():
    example = Path(__file__).resolve().parents[3] / "examples" / "project-duration-overlay.json"
    overlay = RulesetOverlay.model_validate_json(example.read_text(encoding="utf-8"))
    default = get_default_ruleset()
    existing = freeze_ruleset(default, overlay=overlay)

    # These revisions include the bundled Cure Wounds execution recipe.
    assert (
        default.binding.data_revision
        == "sha256:332acdd355bab6f21b5045ff42ad0c18e57db7e12764f00d9a940e9040da3ccd"
    )
    assert (
        existing.binding.data_revision
        == "sha256:1fd1b4150ab17b6b83737f5dd5717eef0997ff0f84b7b99779c34cf94c58bae6"
    )
    assert "spell_turn_clocks" not in overlay.model_dump()
    for ruleset in (default, existing):
        assert ruleset.spell_turn_clock_ids == frozenset()
        for spell in ("longstrider", "aid"):
            assert ruleset.spell_turn_clock(spell) is None


def test_only_covered_finite_spell_can_declare_a_boundary(reviewed_longstrider_loader):
    overlay = overlay_for(SpellTurnClock(anchor="source", phase="turn_end"))
    off_scope = overlay.model_copy(
        update={"spell_turn_clocks": {"aid": overlay.spell_turn_clocks["longstrider"]}}
    )
    with pytest.raises(RulesetBindingError, match="covered finite elapsed aid"):
        freeze_ruleset(reviewed_longstrider_loader, overlay=off_scope)

    durations = overlay.spell_durations
    durations.overrides["longstrider"] = "until_long_rest"
    with pytest.raises(RulesetBindingError, match="covered finite elapsed longstrider"):
        freeze_ruleset(reviewed_longstrider_loader, overlay=overlay)

    durations.overrides["longstrider"] = FixedSpellDuration(rounds=3)
    bound = freeze_ruleset(reviewed_longstrider_loader, overlay=overlay)
    original_binding = bound.binding
    overlay.spell_turn_clocks["longstrider"] = SpellTurnClock(anchor="target", phase="turn_start")
    assert bound.spell_turn_clock_ids == frozenset({"longstrider"})
    assert bound.spell_turn_clock("longstrider") == SpellTurnClock(
        anchor="source", phase="turn_end"
    )
    assert freeze_ruleset(reviewed_longstrider_loader, overlay=overlay).binding != original_binding


def test_binding_rejects_elapsed_spells_without_a_combat_boundary_adapter():
    spell = BundledAssetLoader().get_spell("aid")
    assert spell is not None
    overlay = RulesetOverlay(
        schema_version="ruleset-overlay/1",
        overlay_id="test-turn-clock",
        revision="1",
        base_ruleset_id="dnd-2024-srd-5.2.1",
        spell_durations=SpellDurationOverlay(applies_to=("aid",), default="canonical"),
        spell_turn_clocks={"aid": SpellTurnClock(anchor="target", phase="turn_end")},
    )
    with pytest.raises(RulesetBindingError, match="no combat boundary adapter for aid"):
        freeze_ruleset(MemoryAssetLoader(spells=[spell]), overlay=overlay)


@pytest.mark.parametrize(
    ("remaining_seconds", "expected_rounds"),
    [(-1, None), (0, None), (1, 1), (6, 1), (7, 2), (13, 3), (3600, 600)],
)
def test_conversion_uses_actual_remaining_seconds(
    reviewed_longstrider_loader, remaining_seconds, expected_rounds
):
    ruleset = freeze_ruleset(
        reviewed_longstrider_loader,
        overlay=overlay_for(SpellTurnClock(anchor="source", phase="turn_end")),
    )
    clock = convert_elapsed_duration(
        ruleset,
        spell_id="longstrider",
        identity=IDENTITY,
        source_actor_id="source",
        remaining_seconds=remaining_seconds,
    )
    if expected_rounds is None:
        assert clock is None
    else:
        assert clock is not None
        assert clock.identity == IDENTITY
        assert clock.remaining_rounds == expected_rounds
        assert clock.remaining_seconds(ruleset) == expected_rounds * 6


@pytest.mark.parametrize(
    ("anchor", "boundary", "actual_actor"),
    [("source", "turn_end", "source"), ("target", "turn_start", "target")],
)
def test_clock_consumes_only_actual_matching_boundary(
    reviewed_longstrider_loader, anchor, boundary, actual_actor
):
    declaration = SpellTurnClock(anchor=anchor, phase=boundary)
    ruleset = freeze_ruleset(reviewed_longstrider_loader, overlay=overlay_for(declaration))
    initial = convert_elapsed_duration(
        ruleset,
        spell_id="longstrider",
        identity=IDENTITY,
        source_actor_id="source",
        remaining_seconds=13,
    )
    assert initial is not None

    other_actor = "target" if actual_actor == "source" else "source"
    other_phase: TurnClockPhase = "turn_start" if boundary == "turn_end" else "turn_end"
    assert initial.consume(actor_id=other_actor, phase=boundary, turn_serial=3) is initial
    assert initial.consume(actor_id=actual_actor, phase=other_phase, turn_serial=3) is initial
    first = initial.consume(actor_id=actual_actor, phase=boundary, turn_serial=3)
    assert first is not None
    assert initial.remaining_seconds(ruleset) == 18
    assert first.remaining_seconds(ruleset) == 12
    assert first.last_consumed_turn_serial == 3
    assert first.consume(actor_id=actual_actor, phase=boundary, turn_serial=3) is first
    assert first.consume(actor_id=actual_actor, phase=boundary, turn_serial=2) is first

    round_trip = CombatDurationClock.model_validate_json(first.model_dump_json())
    assert round_trip == first
    second = round_trip.consume(actor_id=actual_actor, phase=boundary, turn_serial=7)
    assert second is not None
    assert second.remaining_seconds(ruleset) == 6
    assert second.consume(actor_id=actual_actor, phase=boundary, turn_serial=10) is None
