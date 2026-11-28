"""Repositories mapping market domain models to SQLAlchemy records.

Repositories flush but never commit; callers own the transaction.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.market import (
    Instrument,
    InstrumentId,
    MarketType,
    OHLCVCandle,
    ProviderInstrumentMapping,
    TimeFrame,
)
from app.infrastructure.persistence.market_records import (
    InstrumentProviderMappingRecord,
    InstrumentRecord,
    OHLCVCandleRecord,
    exact_numeric,
)

# Nine bind parameters per row keeps each batch well below PostgreSQL's limit.
_CANDLE_BATCH_SIZE = 1000


def _to_instrument(record: InstrumentRecord) -> Instrument:
    return Instrument(
        id=InstrumentId(record.id),
        symbol=record.symbol,
        base_asset=record.base_asset,
        quote_asset=record.quote_asset,
        market_type=MarketType(record.market_type),
        is_active=record.is_active,
    )


class InstrumentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, instrument: Instrument) -> None:
        self._session.add(
            InstrumentRecord(
                id=instrument.id,
                symbol=instrument.symbol,
                base_asset=instrument.base_asset,
                quote_asset=instrument.quote_asset,
                market_type=instrument.market_type.value,
                is_active=instrument.is_active,
            )
        )
        await self._session.flush()

    async def get(self, instrument_id: InstrumentId) -> Instrument | None:
        record = await self._session.get(InstrumentRecord, instrument_id)
        return _to_instrument(record) if record is not None else None

    async def add_provider_mapping(self, mapping: ProviderInstrumentMapping) -> None:
        self._session.add(
            InstrumentProviderMappingRecord(
                source=mapping.source,
                external_id=mapping.external_id,
                instrument_id=mapping.instrument_id,
            )
        )
        await self._session.flush()

    async def get_by_provider_id(self, source: str, external_id: str) -> Instrument | None:
        record = await self._session.scalar(
            select(InstrumentRecord)
            .join(
                InstrumentProviderMappingRecord,
                InstrumentProviderMappingRecord.instrument_id == InstrumentRecord.id,
            )
            .where(
                InstrumentProviderMappingRecord.source == source,
                InstrumentProviderMappingRecord.external_id == external_id,
            )
        )
        return _to_instrument(record) if record is not None else None

    async def get_provider_mapping(
        self, instrument_id: InstrumentId, source: str
    ) -> ProviderInstrumentMapping | None:
        record = await self._session.scalar(
            select(InstrumentProviderMappingRecord).where(
                InstrumentProviderMappingRecord.instrument_id == instrument_id,
                InstrumentProviderMappingRecord.source == source,
            )
        )
        if record is None:
            return None
        return ProviderInstrumentMapping(
            instrument_id=InstrumentId(record.instrument_id),
            source=record.source,
            external_id=record.external_id,
        )


@dataclass(frozen=True, slots=True)
class CandleInsertResult:
    inserted: int
    duplicates: int


def _candle_row(candle: OHLCVCandle) -> dict[str, Any]:
    if not candle.is_final:
        raise ValueError("Only finalized candles can be persisted")
    return {
        "instrument_id": candle.instrument_id,
        "timeframe": candle.timeframe.value,
        "open_time": candle.open_time,
        "open_price": exact_numeric(candle.open, "open"),
        "high_price": exact_numeric(candle.high, "high"),
        "low_price": exact_numeric(candle.low, "low"),
        "close_price": exact_numeric(candle.close, "close"),
        "volume": exact_numeric(candle.volume, "volume"),
        "source": candle.source,
    }


def _to_candle(record: OHLCVCandleRecord) -> OHLCVCandle:
    timeframe = TimeFrame(record.timeframe)
    return OHLCVCandle(
        instrument_id=InstrumentId(record.instrument_id),
        timeframe=timeframe,
        open_time=record.open_time,
        close_time=timeframe.interval_end(record.open_time),
        open=record.open_price,
        high=record.high_price,
        low=record.low_price,
        close=record.close_price,
        volume=record.volume,
        is_final=True,
        source=record.source,
    )


class CandleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add_finalized(self, candles: Sequence[OHLCVCandle]) -> CandleInsertResult:
        """Insert finalized candles; existing candles with the same key are left unchanged."""
        rows = [_candle_row(candle) for candle in candles]
        inserted = 0
        for start in range(0, len(rows), _CANDLE_BATCH_SIZE):
            statement = (
                insert(OHLCVCandleRecord)
                .values(rows[start : start + _CANDLE_BATCH_SIZE])
                .on_conflict_do_nothing(
                    constraint="uq_ohlcv_candles_instrument_timeframe_open_time_source"
                )
                .returning(OHLCVCandleRecord.id)
            )
            inserted += len((await self._session.scalars(statement)).all())
        return CandleInsertResult(inserted=inserted, duplicates=len(rows) - inserted)

    async def list_range(
        self,
        instrument_id: InstrumentId,
        timeframe: TimeFrame,
        source: str,
        start: datetime,
        end: datetime,
    ) -> list[OHLCVCandle]:
        """Return candles with ``start <= open_time < end`` in chronological order."""
        if start.utcoffset() is None or end.utcoffset() is None:
            raise ValueError("start and end must be timezone-aware")
        records = await self._session.scalars(
            select(OHLCVCandleRecord)
            .where(
                OHLCVCandleRecord.instrument_id == instrument_id,
                OHLCVCandleRecord.timeframe == timeframe.value,
                OHLCVCandleRecord.source == source,
                OHLCVCandleRecord.open_time >= start,
                OHLCVCandleRecord.open_time < end,
            )
            .order_by(OHLCVCandleRecord.open_time)
        )
        return [_to_candle(record) for record in records]

    async def list_page(
        self,
        instrument_id: InstrumentId,
        timeframe: TimeFrame,
        start: datetime,
        end: datetime,
        limit: int,
        source: str | None = None,
    ) -> list[OHLCVCandle]:
        """Return at most ``limit`` candles with ``start <= open_time < end``.

        Rows are ordered by ``open_time`` and then ``source``; without ``source``
        every source is included. Only the requested rows are fetched.
        """
        _require_aware(start, end)
        if limit < 1:
            raise ValueError("limit must be positive")
        statement = (
            select(OHLCVCandleRecord)
            .where(*_range_filter(instrument_id, timeframe, start, end))
            .order_by(OHLCVCandleRecord.open_time, OHLCVCandleRecord.source)
            .limit(limit)
        )
        if source is not None:
            statement = statement.where(OHLCVCandleRecord.source == source)
        return [_to_candle(record) for record in await self._session.scalars(statement)]

    async def list_sources(
        self,
        instrument_id: InstrumentId,
        timeframe: TimeFrame,
        start: datetime,
        end: datetime,
        limit: int,
    ) -> list[str]:
        """Return up to ``limit`` distinct sources with candles in the range, sorted."""
        _require_aware(start, end)
        statement = (
            select(OHLCVCandleRecord.source)
            .where(*_range_filter(instrument_id, timeframe, start, end))
            .distinct()
            .order_by(OHLCVCandleRecord.source)
            .limit(limit)
        )
        return list(await self._session.scalars(statement))


def _require_aware(start: datetime, end: datetime) -> None:
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("start and end must be timezone-aware")


def _range_filter(
    instrument_id: InstrumentId, timeframe: TimeFrame, start: datetime, end: datetime
) -> tuple[ColumnElement[bool], ...]:
    return (
        OHLCVCandleRecord.instrument_id == instrument_id,
        OHLCVCandleRecord.timeframe == timeframe.value,
        OHLCVCandleRecord.open_time >= start,
        OHLCVCandleRecord.open_time < end,
    )
