"""Embedded monster item ranges survive translation as typed data."""

import pytest

from dnd5e_srd_data import BundledAssetLoader
from dnd5e_srd_data.schema.monster import MonsterAction
from tools.translators.foundry import _embedded_attack_item_range


@pytest.mark.parametrize(
    "monster_slug,action_slug,normal_ft,maximum_ft",
    [
        ("bandit", "light-crossbow", 80, 320),
        ("assassin", "light-crossbow", 80, 320),
        ("centaur-trooper", "longbow", 150, 600),
    ],
)
def test_canonical_range_matches_translated_embedded_item(
    monster_slug, action_slug, normal_ft, maximum_ft
):
    monster = BundledAssetLoader().get_monster(monster_slug)
    action = next(a for a in monster.actions if a.slug == action_slug)
    assert action.range is not None
    assert (action.range.value, action.range.long) == (normal_ft, maximum_ft)
    assert action.activities[0].range.value == str(normal_ft)
    translated = _embedded_attack_item_range(
        {"range": {"value": normal_ft, "long": maximum_ft, "units": "ft"}},
        action.activities,
    )
    assert translated == action.range
    assert _embedded_attack_item_range({}, action.activities) is None
    assert MonsterAction.model_validate_json(action.model_dump_json()).range == action.range


def test_all_shipped_parent_long_ranges_are_typed():
    """The sixteen currently shipped source-backed long bands remain present."""
    loader = BundledAssetLoader()
    expected = {
        "assassin",
        "bandit",
        "centaur-trooper",
        "goblin-boss",
        "goblin-warrior",
        "hobgoblin-captain",
        "hobgoblin-warrior",
        "knight",
        "scout",
        "skeleton",
        "spy",
        "tough",
        "tough-boss",
        "warrior-veteran",
        "wererat",
        "weretiger",
    }
    actual = {
        slug
        for slug in loader.list_slugs("monsters")
        if any(
            action.range is not None and action.range.long is not None
            for action in loader.get_monster(slug).actions
        )
    }
    assert actual == expected


def test_absent_item_range_stays_absent_on_regeneration():
    action = next(
        a for a in BundledAssetLoader().get_monster("bandit").actions if a.slug == "scimitar"
    )
    assert action.range is None
    assert "range" not in action.model_dump(mode="json")
    assert (
        _embedded_attack_item_range(
            {"range": {"value": True, "long": 320, "units": "ft"}},
            next(
                a
                for a in BundledAssetLoader().get_monster("bandit").actions
                if a.slug == "light-crossbow"
            ).activities,
        )
        is None
    )
