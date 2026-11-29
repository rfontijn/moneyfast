"""Signal table. Domain validation lives in ``app.signals``."""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.infrastructure.database import Base

SIGNAL_UNIQUE_CONSTRAINT = "uq_signals_instrument_source_timeframe_open_time_strategy"
SIGNAL_HISTORY_INDEX = "ix_signals_instrument_timeframe_signal_time"


class SignalRecord(Base):
    """LONG signals with reference levels; not orders and not risk-validated."""

    __tablename__ = "signals"
    __table_args__ = (
        UniqueConstraint(
            "instrument_id",
            "source",
            "timeframe",
            "candle_open_time",
            "strategy_id",
            "strategy_version",
            name=SIGNAL_UNIQUE_CONSTRAINT,
        ),
        Index(SIGNAL_HISTORY_INDEX, "instrument_id", "timeframe", "signal_time"),
        CheckConstraint("direction = 'long'", name="long_direction"),
        CheckConstraint("technical_score BETWEEN 0 AND 100", name="technical_score_range"),
        CheckConstraint("score_trend BETWEEN 0 AND 1", name="score_trend_range"),
        CheckConstraint("score_volume BETWEEN 0 AND 1", name="score_volume_range"),
        CheckConstraint("score_rsi BETWEEN 0 AND 1", name="score_rsi_range"),
        CheckConstraint("stop_loss > 0", name="positive_stop_loss"),
        CheckConstraint(
            "stop_loss < reference_entry_price AND reference_entry_price < take_profit",
            name="price_levels",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    instrument_id: Mapped[UUID] = mapped_column(ForeignKey("instruments.id", ondelete="RESTRICT"))
    source: Mapped[str] = mapped_column(String(32))
    timeframe: Mapped[str] = mapped_column(String(8))
    candle_open_time: Mapped[datetime]
    candle_close_time: Mapped[datetime]
    signal_time: Mapped[datetime]
    direction: Mapped[str] = mapped_column(String(8))
    strategy_id: Mapped[str] = mapped_column(String(64))
    strategy_version: Mapped[str] = mapped_column(String(32))
    # Decimals are stored as JSON strings, never as floats.
    strategy_config: Mapped[dict[str, Any]] = mapped_column(JSONB)
    signal_config: Mapped[dict[str, Any]] = mapped_column(JSONB)
    reference_entry_price: Mapped[Decimal]
    stop_loss: Mapped[Decimal]
    take_profit: Mapped[Decimal]
    risk_per_unit: Mapped[Decimal]
    technical_score: Mapped[int]
    score_trend: Mapped[Decimal]
    score_volume: Mapped[Decimal]
    score_rsi: Mapped[Decimal]
    # Ordered list of [name, decimal string] pairs.
    supporting_indicators: Mapped[list[list[str]]] = mapped_column(JSONB)
    explanation: Mapped[str] = mapped_column(Text)
    scan_id: Mapped[UUID]
    recorded_at: Mapped[datetime] = mapped_column(server_default=func.now())
