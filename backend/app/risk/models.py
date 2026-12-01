"""Strict snapshot contracts for advisory LONG spot risk assessments."""

from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Self

from pydantic import Field, model_validator

from app.domain.market import FeeRates, Instrument, Ticker, TradingRules
from app.domain.market.values import (
    AssetCode,
    DomainModel,
    NonNegativeDecimal,
    PositiveDecimal,
    UtcDatetime,
)
from app.signals.models import Signal

PositiveFraction = Annotated[Decimal, Field(gt=0, le=1, allow_inf_nan=False)]
CostFraction = Annotated[Decimal, Field(ge=0, lt=1, allow_inf_nan=False)]
PositiveInteger = Annotated[int, Field(gt=0)]
NonNegativeInteger = Annotated[int, Field(ge=0)]


class RiskLimits(DomainModel):
    """All limits are explicit. Fractions use 0.01 for 1%, never percentages."""

    max_risk_per_trade_fraction: PositiveFraction
    max_daily_loss_fraction: PositiveFraction
    max_instrument_exposure_fraction: PositiveFraction
    min_reward_risk_ratio: PositiveDecimal
    max_spread_fraction: CostFraction
    max_slippage_fraction: CostFraction
    max_entry_deviation_fraction: CostFraction
    max_open_positions: PositiveInteger
    max_quote_age_seconds: PositiveInteger
    max_rules_age_seconds: PositiveInteger
    max_fee_age_seconds: PositiveInteger


class PortfolioRiskSnapshot(DomainModel):
    """Caller-defined daily loss and exposure, all in the target quote asset.

    Daily loss is a non-negative loss magnitude, including every loss component
    required by the caller's portfolio definition. No day boundary or PnL is inferred.
    """

    quote_asset: AssetCode
    equity: PositiveDecimal
    day_start_equity: PositiveDecimal
    available_quote_balance: NonNegativeDecimal
    daily_loss: NonNegativeDecimal
    open_positions: NonNegativeInteger
    instrument_exposure: NonNegativeDecimal


class RiskAssessmentInput(DomainModel):
    signal: Signal
    instrument: Instrument
    ticker: Ticker
    trading_rules: TradingRules
    fee_rates: FeeRates
    portfolio: PortfolioRiskSnapshot
    evaluated_at: UtcDatetime


class RiskAssessmentStatus(StrEnum):
    ELIGIBLE = "eligible"
    REJECTED = "rejected"


class RiskAssessment(DomainModel):
    """An estimate under supplied assumptions, never an order authorization."""

    status: RiskAssessmentStatus
    reasons: tuple[str, ...]
    quantity: PositiveDecimal | None = None
    estimated_entry_fill: PositiveDecimal | None = None
    estimated_stop_fill: PositiveDecimal | None = None
    estimated_target_fill: PositiveDecimal | None = None
    estimated_risk: PositiveDecimal | None = None
    estimated_reward: PositiveDecimal | None = None
    reward_risk_ratio: PositiveDecimal | None = None
    explanation: str

    @model_validator(mode="after")
    def _validate_assessment(self) -> Self:
        proposal = (
            self.quantity,
            self.estimated_entry_fill,
            self.estimated_stop_fill,
            self.estimated_target_fill,
            self.estimated_risk,
            self.estimated_reward,
            self.reward_risk_ratio,
        )
        if self.status is RiskAssessmentStatus.ELIGIBLE:
            if self.reasons or any(value is None for value in proposal):
                raise ValueError("eligible requires all proposal fields and no rejection reasons")
        elif not self.reasons or any(value is not None for value in proposal):
            raise ValueError("rejected requires reasons and no proposal fields")
        return self
