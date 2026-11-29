"""RUO-123 exact-source temporary HP ending decision."""

import pytest

from dnd5e_engine.evaluation_temp_hp import TempHPEndRequest, decide_temp_hp_end


@pytest.mark.parametrize(
    ("balance", "source", "clears", "after"),
    [
        (4, "ending", True, (0, None)),
        (4, "ending", False, (4, "ending")),
        (0, None, True, (0, None)),
        (4, "replacement", True, (4, "replacement")),
    ],
)
def test_only_explicit_rule_with_matching_live_source_clears(balance, source, clears, after):
    request = TempHPEndRequest(
        effect_instance_id="ending",
        expected_balance=balance,
        expected_source=source,
        clears_on_end=clears,
    )
    decision = decide_temp_hp_end(request)
    assert (decision.balance, decision.source) == after
    assert (decision.expected_balance, decision.expected_source) == (balance, source)


def test_exhausted_balance_cannot_keep_source():
    with pytest.raises(ValueError, match="Zero temporary HP"):
        TempHPEndRequest(
            effect_instance_id="ending",
            expected_balance=0,
            expected_source="ending",
            clears_on_end=True,
        )
