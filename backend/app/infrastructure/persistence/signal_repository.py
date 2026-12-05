"""Repository mapping signals to SQLAlchemy records.

The repository flushes but never commits; callers own the transaction.
"""

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.market import InstrumentId, TimeFrame
from app.infrastructure.persistence.market_records import exact_numeric
from app.infrastructure.persistence.signal_records import SIGNAL_UNIQUE_CONSTRAINT, SignalRecord
from app.signals.models import ScoreComponents, Signal, SignalConfig
from app.strategies.models import StrategyDirection
from app.strategies.registry import config_type_for

logger = logging.getLogger(__name__)

_NUMERIC_FIELDS = (
    "reference_entry_price",
    "stop_loss",
    "take_profit",
    "risk_per_unit",
    "score_trend",
    "score_volume",
    "score_rsi",
)
_SCORE_FIELDS = ("score_trend", "score_volume", "score_rsi")


@dataclass(frozen=True, slots=True)
class SignalInsertResult:
    inserted: int
    duplicates: int
    rejected: int


def _signal_row(signal: Signal, scan_id: UUID) -> dict[str, Any]:
    components = signal.score_components
    return {
        "id": uuid4(),
        "instrument_id": signal.instrument_id,
        "source": signal.source,
        "timeframe": signal.timeframe.value,
        "candle_open_time": signal.candle_open_time,
        "candle_close_time": signal.candle_close_time,
        "signal_time": signal.signal_time,
        "direction": signal.direction.value,
        "strategy_id": signal.strategy_id,
        "strategy_version": signal.strategy_version,
        "strategy_config": signal.strategy_config.model_dump(mode="json"),
        "signal_config": signal.signal_config.model_dump(mode="json"),
        "reference_entry_price": signal.reference_entry_price,
        "stop_loss": signal.stop_loss,
        "take_profit": signal.take_profit,
        "risk_per_unit": signal.risk_per_unit,
        "technical_score": int(signal.technical_score),
        "score_trend": components.trend,
        "score_volume": components.volume,
        "score_rsi": components.rsi,
        "supporting_indicators": [
            [name, str(value)] for name, value in signal.supporting_indicators
        ],
        "explanation": signal.explanation,
        "scan_id": scan_id,
    }


def _rejection_reason(row: dict[str, Any]) -> str | None:
    """Reason why a row would be rounded or violate a table check; ``None`` when valid."""
    for field in _NUMERIC_FIELDS:
        try:
            exact_numeric(row[field], field)
        except ValueError:
            return f"numeric_not_exact:{field}"
    if row["direction"] != StrategyDirection.LONG.value:
        return "direction_not_long"
    if not 0 <= row["technical_score"] <= 100:
        return "technical_score_out_of_range"
    for field in _SCORE_FIELDS:
        if not 0 <= row[field] <= 1:
            return f"score_out_of_range:{field}"
    if row["stop_loss"] <= 0:
        return "stop_loss_not_positive"
    if not row["stop_loss"] < row["reference_entry_price"] < row["take_profit"]:
        return "price_levels_invalid"
    return None


def _to_signal(record: SignalRecord) -> Signal:
    """Fully validated mapping back to the domain signal."""
    config_type = config_type_for(record.strategy_id, record.strategy_version)
    return Signal(
        instrument_id=InstrumentId(record.instrument_id),
        source=record.source,
        timeframe=TimeFrame(record.timeframe),
        candle_open_time=record.candle_open_time,
        candle_close_time=record.candle_close_time,
        signal_time=record.signal_time,
        direction=StrategyDirection(record.direction),
        strategy_id=record.strategy_id,
        strategy_version=record.strategy_version,
        # JSON validation accepts the stored decimal strings under strict mode.
        strategy_config=config_type.model_validate_json(json.dumps(record.strategy_config)),
        reference_entry_price=record.reference_entry_price,
        stop_loss=record.stop_loss,
        take_profit=record.take_profit,
        risk_per_unit=record.risk_per_unit,
        technical_score=Decimal(record.technical_score),
        score_components=ScoreComponents(
            trend=record.score_trend, volume=record.score_volume, rsi=record.score_rsi
        ),
        supporting_indicators=tuple(
            (name, Decimal(value)) for name, value in record.supporting_indicators
        ),
        signal_config=SignalConfig.model_validate_json(json.dumps(record.signal_config)),
        explanation=record.explanation,
    )


class SignalRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_exact(
        self,
        instrument_id: InstrumentId,
        source: str,
        timeframe: TimeFrame,
        candle_open_time: datetime,
        strategy_id: str,
        strategy_version: str,
    ) -> Signal | None:
        """Load one unique stored signal, including its concrete strategy configuration."""
        record = await self._session.scalar(
            select(SignalRecord).where(
                SignalRecord.instrument_id == instrument_id,
                SignalRecord.source == source,
                SignalRecord.timeframe == timeframe.value,
                SignalRecord.candle_open_time == candle_open_time,
                SignalRecord.strategy_id == strategy_id,
                SignalRecord.strategy_version == strategy_version,
            )
        )
        return None if record is None else _to_signal(record)

    async def add_signals(self, signals: Sequence[Signal], scan_id: UUID) -> SignalInsertResult:
        """Insert valid signals; existing signals with the same key are left unchanged.

        Every row is checked first. A signal that would be rounded or violate a table check
        is skipped and logged without payload; valid signals of the same call are stored.
        """
        rows: list[dict[str, Any]] = []
        rejected = 0
        for signal in signals:
            row = _signal_row(signal, scan_id)
            reason = _rejection_reason(row)
            if reason is None:
                rows.append(row)
                continue
            rejected += 1
            logger.warning(
                "Signal rejected",
                extra={
                    "event": "signals.persist_rejected",
                    "instrument_id": str(signal.instrument_id),
                    "reason": reason,
                },
            )
        if not rows:
            return SignalInsertResult(inserted=0, duplicates=0, rejected=rejected)
        statement = (
            insert(SignalRecord)
            .values(rows)
            .on_conflict_do_nothing(constraint=SIGNAL_UNIQUE_CONSTRAINT)
            .returning(SignalRecord.id)
        )
        inserted = len((await self._session.scalars(statement)).all())
        return SignalInsertResult(
            inserted=inserted, duplicates=len(rows) - inserted, rejected=rejected
        )

    async def list_page(
        self,
        instrument_id: InstrumentId,
        timeframe: TimeFrame,
        start: datetime,
        end: datetime,
        limit: int,
        source: str | None = None,
        strategy_id: str | None = None,
    ) -> list[Signal]:
        """Return at most ``limit`` signals with ``start <= signal_time < end``.

        Rows are ordered by ``signal_time``, ``source``, ``strategy_id`` and
        ``strategy_version``; without a filter every source or strategy is included.
        """
        if start.utcoffset() is None or end.utcoffset() is None:
            raise ValueError("start and end must be timezone-aware")
        if limit < 1:
            raise ValueError("limit must be positive")
        statement = (
            select(SignalRecord)
            .where(
                SignalRecord.instrument_id == instrument_id,
                SignalRecord.timeframe == timeframe.value,
                SignalRecord.signal_time >= start,
                SignalRecord.signal_time < end,
            )
            .order_by(
                SignalRecord.signal_time,
                SignalRecord.source,
                SignalRecord.strategy_id,
                SignalRecord.strategy_version,
            )
            .limit(limit)
        )
        if source is not None:
            statement = statement.where(SignalRecord.source == source)
        if strategy_id is not None:
            statement = statement.where(SignalRecord.strategy_id == strategy_id)
        return [_to_signal(record) for record in await self._session.scalars(statement)]
