"""Neutral combat phases preserve valid static cover for later attack geometry."""

import pytest

from dnd5e_engine.evaluation_class_dependencies import operation_dependencies
from dnd5e_engine.evaluation_preflight import snapshot_support_failure
from dnd5e_engine.evaluation_turn import evaluate_opening_turn, evaluate_turn
from tests.evaluation_support import synthetic_loader
from tests.test_stateless_turn import turn_case


def _with_grid(request, **grid_changes):
    """Keep the actor and combat state fixed while changing one scene input."""
    snapshot = request.state_snapshot
    scene = snapshot.scene_state
    grid = scene.grid.model_copy(update=grid_changes)
    return request.model_copy(
        update={
            "state_snapshot": snapshot.model_copy(
                update={"scene_state": scene.model_copy(update={"grid": grid})}
            )
        }
    )


@pytest.mark.parametrize("degree", ["half", "three_quarters", "total"])
def test_opening_and_pass_preserve_static_cover(degree):
    request, _, _ = turn_case()
    request = _with_grid(request, cover_cells={"1,0": degree})
    assert snapshot_support_failure(request.state_snapshot, movement=True) == (
        "only a plain, brightly lit grid is admitted"
    )
    opening = evaluate_opening_turn(
        request.state_snapshot,
        schema_version=request.schema_version,
        ruleset_binding=request.ruleset_binding,
        rng_context=request.rng_context,
        loader=synthetic_loader(),
    )
    assert opening.evaluation["status"] == "accepted", opening.evaluation["error"]
    assert opening.candidate_state.scene_state.grid.cover_cells == {"1,0": degree}
    passed = evaluate_turn(request, synthetic_loader())
    assert passed["status"] == "accepted", passed["error"]


@pytest.mark.parametrize("cover", [{"99,0": "half"}, {"bad": "half"}])
def test_invalid_cover_cell_still_fails_neutral_turn(cover):
    request, _, _ = turn_case()
    request = _with_grid(request, cover_cells=cover)
    opening = evaluate_opening_turn(
        request.state_snapshot,
        schema_version=request.schema_version,
        ruleset_binding=request.ruleset_binding,
        rng_context=request.rng_context,
        loader=synthetic_loader(),
    )
    assert opening.evaluation["status"] == "unsupported"
    assert opening.candidate_state is None


def test_foundation_cover_option_does_not_admit_movement_obstacles():
    request, _, _ = turn_case()
    covered = _with_grid(request, cover_cells={"1,0": "half"})
    assert (
        operation_dependencies(
            covered.state_snapshot, synthetic_loader(), allow_authored_cover=True
        )
        is None
    )
    for extra in ({"blocked_cells": ["2,0"]}, {"difficult_terrain_cells": ["2,0"]}):
        changed = _with_grid(covered, **extra)
        assert (
            operation_dependencies(
                changed.state_snapshot, synthetic_loader(), allow_authored_cover=True
            )
            == "only a plain, brightly lit grid is admitted"
        )


@pytest.mark.parametrize(
    "other_grid",
    [{"default_lighting": "dark"}, {"lighting": {"1,0": "dark"}}],
)
def test_static_cover_does_not_admit_other_unreviewed_environment(other_grid):
    request, _, _ = turn_case()
    request = _with_grid(request, cover_cells={"1,0": "half"}, **other_grid)
    opening = evaluate_opening_turn(
        request.state_snapshot,
        schema_version=request.schema_version,
        ruleset_binding=request.ruleset_binding,
        rng_context=request.rng_context,
        loader=synthetic_loader(),
    )
    assert opening.evaluation["status"] == "unsupported"
    assert opening.candidate_state is None


def test_static_cover_can_preserve_reviewed_sunlight_for_neutral_turn():
    request, _, _ = turn_case()
    request = _with_grid(request, cover_cells={"1,0": "half"}, sunlight=True)
    opening = evaluate_opening_turn(
        request.state_snapshot,
        schema_version=request.schema_version,
        ruleset_binding=request.ruleset_binding,
        rng_context=request.rng_context,
        loader=synthetic_loader(),
    )
    assert opening.evaluation["status"] == "accepted"
    assert opening.candidate_state is not None
