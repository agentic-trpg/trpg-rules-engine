"""Explicit C13 round-close events absent from the historical executor."""

from dnd5e_engine.events import RoundEnded, RoundStarted


def with_round_ends(legacy_events):
    """Expect exactly one close immediately before each historical next-round start."""
    expected = []
    for event in legacy_events:
        if isinstance(event, RoundStarted):
            expected.append(RoundEnded(round_number=event.round_number - 1))
        expected.append(event)
    return tuple(expected)


def assert_legacy_mechanics(actual, legacy, *, combat_fields=(), actor_fields=None):
    """Compare full snapshots after excluding named historical turn bookkeeping."""
    actual_data = actual.model_dump(mode="python")
    legacy_data = legacy.model_dump(mode="python")
    actor_fields = actor_fields or {}
    for data in (actual_data, legacy_data):
        for field in combat_fields:
            data["combat_state"].pop(field)
        for actor in data["character_states"]:
            for field in actor_fields.get(actor["entity_id"], ()):
                actor.pop(field)
    assert actual_data == legacy_data
