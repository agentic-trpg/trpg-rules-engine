"""Coverage backfill — public death-save loop helpers.

``roll_death_save`` and ``reset_death_saves`` are in
``dnd5e_engine.death_saves.__all__`` and are wired into the orchestrator's
``_maybe_roll_death_save`` dying-PC turn loop. Tapestria's integration suite
asserts the resulting ``DeathSaveRolled`` events through the orchestrator +
Redis projection (host-only), but no ported *engine* test exercised the helper
directly. These hermetic tests cover the SRD outcomes (success, failure,
nat-20 revive, nat-1 double-failure, stabilize, die) against the real public
signature. Zero I/O; RNG injected.
"""

from __future__ import annotations

import pytest

from dnd5e_engine.death_saves import reset_death_saves, roll_death_save
from dnd5e_engine.events import DeathSaveRolled
from dnd5e_engine.types.combat import Combatant


class _FixedRng:
    """Minimal ``random.Random`` stand-in returning a fixed d20 roll."""

    def __init__(self, value: int) -> None:
        self._value = value

    def randint(self, a: int, b: int) -> int:
        return self._value


class _SequenceRng:
    """Return recorded faces in draw order to expose disadvantage selection."""

    def __init__(self, *faces: int) -> None:
        self.faces = iter(faces)

    def randint(self, a: int, b: int) -> int:
        return next(self.faces)


def _dying_pc(death_saves: dict | None = None) -> Combatant:
    return Combatant(
        entity_id="char:aaaaaaaaaaaa",
        entity_type="Character",
        name="Korg",
        initiative=10,
        hp_current=0,
        hp_max=20,
        is_alive=True,
        death_saves=death_saves or {},
    )


def test_first_roll_success_emits_started_and_rolled() -> None:
    result = roll_death_save(_dying_pc(), _FixedRng(15))

    event_types = [e.type for e in result.events]
    assert event_types == ["death_save_started", "death_save_rolled"]
    rolled = result.events[1]
    assert rolled.outcome == "success"
    assert rolled.roll_total == 15
    assert rolled.natural == 15
    assert rolled.dice_expression == "1d20"
    assert rolled.roll_detail.d20.faces == [15]
    assert rolled.roll_detail.d20.kept_index == 0
    assert result.outcome == "ongoing"
    assert result.combatant.death_saves == {
        "successes": 1,
        "failures": 0,
        "is_stable": False,
    }


def test_normal_failure_increments_failures() -> None:
    result = roll_death_save(_dying_pc(), _FixedRng(7))

    assert result.events[-1].outcome == "failure"
    assert result.outcome == "ongoing"
    assert result.combatant.death_saves["failures"] == 1


def test_third_success_stabilizes() -> None:
    result = roll_death_save(
        _dying_pc({"successes": 2, "failures": 0, "is_stable": False}),
        _FixedRng(11),
    )

    assert result.outcome == "stabilized"
    assert any(e.type == "stabilized" for e in result.events)
    assert result.combatant.death_saves["is_stable"] is True
    # Not a first roll → no DeathSaveStarted.
    assert not any(e.type == "death_save_started" for e in result.events)


def test_third_failure_kills() -> None:
    result = roll_death_save(
        _dying_pc({"successes": 0, "failures": 2, "is_stable": False}),
        _FixedRng(3),
    )

    assert result.outcome == "dead"
    death_events = [e for e in result.events if e.type == "death"]
    assert death_events
    assert death_events[0].reason == "death_saves"
    assert result.combatant.is_alive is False


def test_nat_one_counts_as_two_failures() -> None:
    result = roll_death_save(_dying_pc(), _FixedRng(1))

    assert result.events[-1].outcome == "crit_failure"
    assert result.combatant.death_saves["failures"] == 2
    assert result.outcome == "ongoing"


def test_nat_twenty_revives_with_one_hp_and_clears_counters() -> None:
    result = roll_death_save(
        _dying_pc({"successes": 1, "failures": 2, "is_stable": False}),
        _FixedRng(20),
    )

    assert result.outcome == "critical_success"
    assert result.events[-1].outcome == "crit_success"
    assert result.combatant.hp_current == 1
    assert result.combatant.is_alive is True
    assert result.combatant.death_saves == {
        "successes": 0,
        "failures": 0,
        "is_stable": False,
    }


@pytest.mark.parametrize(
    ("face", "outcome", "successes", "failures"),
    [
        (1, "crit_failure", 0, 2),
        (7, "failure", 0, 1),
        (15, "success", 1, 0),
        (20, "crit_success", 0, 0),
    ],
)
def test_death_save_event_preserves_actual_face_and_outcome(
    face: int, outcome: str, successes: int, failures: int
) -> None:
    result = roll_death_save(_dying_pc(), _FixedRng(face))
    rolled = next(event for event in result.events if event.type == "death_save_rolled")
    assert (rolled.natural, rolled.roll_total, rolled.outcome) == (face, face, outcome)
    assert (rolled.running_successes, rolled.running_failures) == (successes, failures)
    assert rolled.roll_detail.d20.faces == [face]
    assert rolled.roll_detail.modifiers == []


def test_death_save_event_preserves_both_disadvantage_faces() -> None:
    result = roll_death_save(
        _dying_pc(), _SequenceRng(20, 7), consume_next_save_modifier=lambda _: True
    )
    rolled = next(event for event in result.events if event.type == "death_save_rolled")
    assert (rolled.advantage, rolled.natural, rolled.roll_total) == ("disadvantage", 7, 7)
    assert rolled.dice_expression == "2d20kl1"
    assert rolled.roll_detail.d20.faces == [20, 7]
    assert rolled.roll_detail.d20.kept_index == 1
    assert rolled.disadvantage_sources == ["effect"]


def test_legacy_death_save_event_round_trips_without_invented_evidence() -> None:
    legacy = {
        "type": "death_save_rolled",
        "target_id": "char:aaaaaaaaaaaa",
        "roll_total": 11,
        "outcome": "success",
        "running_successes": 1,
        "running_failures": 0,
    }
    assert DeathSaveRolled.model_validate(legacy).model_dump(mode="json") == legacy


def test_reset_death_saves_clears_dict() -> None:
    pc = _dying_pc({"successes": 2, "failures": 1, "is_stable": False})
    cleared = reset_death_saves(pc)
    assert cleared.death_saves == {}
    # Original is untouched (pydantic model_copy).
    assert pc.death_saves == {"successes": 2, "failures": 1, "is_stable": False}


# ---------------------------------------------------------------------------
# F2c — the death save goes through the shared D20 Test primitive
# ---------------------------------------------------------------------------


def test_death_save_draws_exactly_one_d20_off_the_seeded_stream() -> None:
    """SRD §Dying: a death save is a d20 with NO modifier and no advantage
    source, so routing it through ``roll_d20_test`` must leave the seeded
    stream byte-identical — one draw, no modifier folded in."""
    import random

    rng = random.Random(20260826)
    reference = random.Random(20260826)
    expected_natural = reference.randint(1, 20)
    expected_next = reference.randint(1, 20)

    result = roll_death_save(_dying_pc(), rng)

    rolled = [e for e in result.events if e.type == "death_save_rolled"]
    assert len(rolled) == 1
    assert rolled[0].roll_total == expected_natural
    assert rng.randint(1, 20) == expected_next
