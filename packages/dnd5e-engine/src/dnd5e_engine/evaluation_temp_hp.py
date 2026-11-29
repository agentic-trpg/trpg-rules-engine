"""Decide one source-bound temporary Hit Point grant without mutating host state."""

from typing import Literal

from pydantic import Field, model_validator

from dnd5e_engine.evaluation_base import EvaluationModel


class TempHPGrantRequest(EvaluationModel):
    """Fix the proposed grant, current balance and exact source before adoption."""

    target_id: str = Field(min_length=1)
    effect_instance_id: str = Field(min_length=1)
    amount: int = Field(ge=0)
    expected_balance: int = Field(ge=0)
    expected_source: str | None
    choice: Literal["keep", "replace"] | None

    @model_validator(mode="after")
    def source_matches_balance(self) -> "TempHPGrantRequest":
        """An exhausted balance cannot retain a grant identity."""
        if self.expected_balance == 0 and self.expected_source is not None:
            raise ValueError("Zero temporary HP cannot retain a source")
        return self


class TempHPGrantDecision(EvaluationModel):
    """Carry either a pending choice or one guarded balance/source replacement."""

    status: Literal["accepted", "needs_choice"]
    target_id: str
    effect_instance_id: str
    amount: int
    choice: Literal["keep", "replace"] | None
    expected_balance: int
    expected_source: str | None
    balance: int | None
    source: str | None


def decide_temp_hp_grant(request: TempHPGrantRequest) -> TempHPGrantDecision:
    """Offer a choice for an existing balance; otherwise adopt the confirmed grant once.

    Keeping the old balance preserves its source even if the new effect remains
    active. Replacing records the new source; the caller persists this result
    with the admitted effect and receipt in its existing transaction.
    """
    if request.expected_balance and request.amount and request.choice is None:
        return TempHPGrantDecision(
            status="needs_choice",
            target_id=request.target_id,
            effect_instance_id=request.effect_instance_id,
            amount=request.amount,
            choice=request.choice,
            expected_balance=request.expected_balance,
            expected_source=request.expected_source,
            balance=None,
            source=None,
        )
    replace = request.amount > 0 and (request.expected_balance == 0 or request.choice == "replace")
    return TempHPGrantDecision(
        status="accepted",
        target_id=request.target_id,
        effect_instance_id=request.effect_instance_id,
        amount=request.amount,
        choice=request.choice,
        expected_balance=request.expected_balance,
        expected_source=request.expected_source,
        balance=request.amount if replace else request.expected_balance,
        source=request.effect_instance_id if replace else request.expected_source,
    )


class TempHPEndRequest(EvaluationModel):
    """Fix the current balance, its source, and an admitted end rule."""

    effect_instance_id: str = Field(min_length=1)
    expected_balance: int = Field(ge=0)
    expected_source: str | None
    clears_on_end: bool

    @model_validator(mode="after")
    def source_matches_balance(self) -> "TempHPEndRequest":
        """An exhausted balance cannot retain a grant identity."""
        if self.expected_balance == 0 and self.expected_source is not None:
            raise ValueError("Zero temporary HP cannot retain a source")
        return self


class TempHPEndDecision(EvaluationModel):
    """Return the guarded balance after one exact effect ends."""

    expected_balance: int
    expected_source: str | None
    balance: int
    source: str | None


def decide_temp_hp_end(request: TempHPEndRequest) -> TempHPEndDecision:
    """Clear only the remaining balance owned by an effect whose rule recalls it."""
    clear = (
        request.clears_on_end
        and request.expected_balance > 0
        and request.expected_source == request.effect_instance_id
    )
    return TempHPEndDecision(
        expected_balance=request.expected_balance,
        expected_source=request.expected_source,
        balance=0 if clear else request.expected_balance,
        source=None if clear else request.expected_source,
    )
