"""Market-data tables. Domain validation lives in ``app.domain.market``."""

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Identity, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.infrastructure.database import Base

NUMERIC_PRECISION = 38
NUMERIC_SCALE = 18


class InstrumentRecord(Base):
    __tablename__ = "instruments"
    __table_args__ = (
        UniqueConstraint("market_type", "symbol", name="uq_instruments_market_type_symbol"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(40))
    base_asset: Mapped[str] = mapped_column(String(20))
    quote_asset: Mapped[str] = mapped_column(String(20))
    # Stored as text so new market types do not require a schema migration.
    market_type: Mapped[str] = mapped_column(String(32))
    is_active: Mapped[bool]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class InstrumentProviderMappingRecord(Base):
    __tablename__ = "instrument_provider_mappings"
    __table_args__ = (
        UniqueConstraint(
            "instrument_id", "source", name="uq_instrument_provider_mappings_instrument_source"
        ),
    )

    source: Mapped[str] = mapped_column(String(32), primary_key=True)
    external_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    instrument_id: Mapped[UUID] = mapped_column(ForeignKey("instruments.id", ondelete="CASCADE"))


class OHLCVCandleRecord(Base):
    """Finalized candles only; open candles are not persisted."""

    __tablename__ = "ohlcv_candles"
    __table_args__ = (
        # Also serves instrument/timeframe/time-range queries through its leading columns.
        UniqueConstraint(
            "instrument_id",
            "timeframe",
            "open_time",
            "source",
            name="uq_ohlcv_candles_instrument_timeframe_open_time_source",
        ),
        CheckConstraint("low_price > 0", name="positive_prices"),
        CheckConstraint(
            "high_price >= GREATEST(open_price, close_price, low_price)"
            " AND low_price <= LEAST(open_price, close_price)",
            name="price_range",
        ),
        CheckConstraint("volume >= 0", name="non_negative_volume"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    instrument_id: Mapped[UUID] = mapped_column(ForeignKey("instruments.id", ondelete="RESTRICT"))
    timeframe: Mapped[str] = mapped_column(String(8))
    open_time: Mapped[datetime]
    open_price: Mapped[Decimal]
    high_price: Mapped[Decimal]
    low_price: Mapped[Decimal]
    close_price: Mapped[Decimal]
    volume: Mapped[Decimal]
    source: Mapped[str] = mapped_column(String(32))
    ingested_at: Mapped[datetime] = mapped_column(server_default=func.now())


def exact_numeric(value: Decimal, field: str) -> Decimal:
    """Reject values that PostgreSQL NUMERIC(38, 18) would round or overflow."""
    # Inspect digits directly: Decimal.normalize() would round to the 28-digit context.
    _, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        raise ValueError(f"{field} must be finite")
    if not any(digits):
        return value
    while exponent < 0 and digits[-1] == 0:
        digits, exponent = digits[:-1], exponent + 1
    fractional_digits = max(0, -exponent)
    integer_digits = max(0, len(digits) + exponent)
    if fractional_digits > NUMERIC_SCALE or integer_digits > NUMERIC_PRECISION - NUMERIC_SCALE:
        raise ValueError(
            f"{field} does not fit NUMERIC({NUMERIC_PRECISION}, {NUMERIC_SCALE}) without rounding"
        )
    return value
