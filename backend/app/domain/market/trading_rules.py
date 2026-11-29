"""Provider-independent trading rules and fee rates per instrument.

A rule that is not known is ``None``: explicitly unknown, never zero or unlimited.
``observed_at`` is supplied by the caller (no clock is read here); it records when the
rules were observed and does not prove that they were valid at any other time.
"""

from decimal import Decimal
from enum import StrEnum
from typing import Annotated

from pydantic import Field

from app.domain.market.values import (
    DataSourceId,
    DomainModel,
    InstrumentId,
    PositiveDecimal,
    UtcDatetime,
)


class MarketStatus(StrEnum):
    """Trading status of a market as observed from its provider."""

    OPEN = "open"
    CLOSED = "closed"
    UNKNOWN = "unknown"


class TradingRules(DomainModel):
    """Snapshot of the trading rules of one instrument on one source.

    Every rule is required to be passed explicitly; ``None`` means unknown. Known steps
    and minimums are positive and finite. Steps are fixed increments: a valid price is a
    whole multiple of ``price_step`` and a valid quantity a whole multiple of
    ``quantity_step``. Providers whose precision is not a fixed step must not be mapped
    onto these fields until that semantics is established.
    """

    instrument_id: InstrumentId
    source: DataSourceId
    observed_at: UtcDatetime
    market_status: MarketStatus
    price_step: PositiveDecimal | None
    quantity_step: PositiveDecimal | None
    minimum_base_quantity: PositiveDecimal | None
    minimum_quote_notional: PositiveDecimal | None


FeeRate = Annotated[Decimal, Field(ge=0, le=1, allow_inf_nan=False)]
"""Fee as a Decimal fraction of the notional: ``0.0025`` means 0.25%."""


class FeeRateOrigin(StrEnum):
    """Where fee rates came from."""

    ACCOUNT = "account"
    """Reported by the provider for the authenticated account."""
    PUBLISHED_SCHEDULE = "published_schedule"
    """Taken from the provider's public fee schedule."""
    ESTIMATE = "estimate"
    """Assumed or configured; proves nothing about the actual account rate."""


class FeeRates(DomainModel):
    """Maker and taker fee rates of one source.

    A rate of ``None`` is unknown; ``Decimal("0")`` is only used when a zero fee is
    known. Rates are fractions in ``[0, 1]``. Rebates (negative fees) are out of scope.
    An estimate never proves the fee rate of an account.
    """

    source: DataSourceId
    observed_at: UtcDatetime
    origin: FeeRateOrigin
    maker_fee_rate: FeeRate | None
    taker_fee_rate: FeeRate | None
