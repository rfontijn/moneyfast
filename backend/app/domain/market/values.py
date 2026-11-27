"""Shared value types for provider-independent market data."""

from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, NewType
from uuid import UUID, uuid4

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints


class DomainModel(BaseModel):
    # Strict mode rejects float/int for Decimal fields, plain strings for enums,
    # lists for tuples and naive datetimes, so no value is coerced implicitly.
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")


class MarketType(StrEnum):
    """Asset class of an instrument. New members do not require a schema change."""

    CRYPTO_SPOT = "crypto_spot"
    STOCK = "stock"


class TradeSide(StrEnum):
    """Side of the aggressing (taker) order of an executed trade."""

    BUY = "buy"
    SELL = "sell"


InstrumentId = NewType("InstrumentId", UUID)


def new_instrument_id() -> InstrumentId:
    return InstrumentId(uuid4())


def to_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


UtcDatetime = Annotated[AwareDatetime, AfterValidator(to_utc)]
"""Timezone-aware datetime normalized to UTC; naive datetimes are rejected."""

FiniteDecimal = Annotated[Decimal, Field(allow_inf_nan=False)]
PositiveDecimal = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
NonNegativeDecimal = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]

DataSourceId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]
"""Generic identifier of a market-data source, for example ``bitvavo``."""

AssetCode = Annotated[str, StringConstraints(pattern=r"^[A-Z0-9][A-Z0-9._-]{0,19}$")]
InstrumentSymbol = Annotated[str, StringConstraints(pattern=r"^[A-Z0-9][A-Z0-9._/-]{0,39}$")]
ExternalId = Annotated[str, StringConstraints(min_length=1, max_length=64)]
