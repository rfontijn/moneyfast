"""Bounded scanner over persisted candles and existing market-data status."""

import asyncio
import hashlib
import json
import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from time import perf_counter
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.market import MarketType, OHLCVCandle, TimeFrame
from app.indicators.engine import IndicatorInputError
from app.indicators.service import IndicatorQuery, compute_indicators
from app.infrastructure.persistence import InstrumentRepository
from app.market_data.candles.history import (
    CandlePage,
    CandleQuery,
    UnknownInstrumentError,
    query_candles,
)
from app.market_data.service import MarketDataService
from app.scanner.assessment import (
    IntegrityTracker,
    MarketDataSnapshot,
    candle_age_reasons,
    classify,
    describe_metrics,
    expected_interval,
    feed_changed,
    missing_candle_reasons,
    observe_feed,
)
from app.scanner.models import (
    FeedObservation,
    InputTrace,
    MarketScanResult,
    ScanOutcome,
    ScanReason,
    ScanRun,
    ScanRunOutcome,
    ScanTarget,
)
from app.scanner.settings import (
    MAX_SCANNER_TARGETS,
    SCAN_DEADLINE_SECONDS,
    SCANNER_VERSION,
    ScannerWatchTarget,
)

logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _unique(reasons: Sequence[ScanReason]) -> tuple[ScanReason, ...]:
    return tuple(dict.fromkeys(reasons))


def _input_trace(candles: Sequence[OHLCVCandle]) -> InputTrace:
    ordered = sorted(candles, key=lambda candle: candle.open_time)
    if not ordered:
        return InputTrace(candle_count=0, first_open_time=None, last_open_time=None, sha256=None)
    serialized = json.dumps(
        [candle.model_dump(mode="json") for candle in ordered],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return InputTrace(
        candle_count=len(ordered),
        first_open_time=ordered[0].open_time,
        last_open_time=ordered[-1].open_time,
        sha256=hashlib.sha256(serialized.encode("utf-8")).hexdigest(),
    )


class ScannerRunCancelled(asyncio.CancelledError):
    def __init__(self, run: ScanRun) -> None:
        super().__init__("Scanner run cancelled")
        self.run = run


class ScannerService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        market_data: MarketDataService,
        targets: tuple[ScannerWatchTarget, ...],
        timeframes: tuple[TimeFrame, ...],
        settlement_delay: timedelta,
        *,
        clock: Callable[[], datetime] = _utc_now,
        deadline_seconds: float = SCAN_DEADLINE_SECONDS,
    ) -> None:
        if len(targets) > MAX_SCANNER_TARGETS:
            raise ValueError(f"at most {MAX_SCANNER_TARGETS} scanner targets are allowed")
        if len({(target.instrument_id, target.source) for target in targets}) != len(targets):
            raise ValueError("scanner instrument and source pairs must be unique")
        if timeframes != (TimeFrame.M1,):
            raise ValueError("the scanner supports only the 1m timeframe")
        if not 0 < deadline_seconds <= SCAN_DEADLINE_SECONDS:
            raise ValueError("scanner deadline must be positive and at most 30 seconds")
        if settlement_delay < timedelta(0):
            raise ValueError("settlement delay cannot be negative")
        self._session_factory = session_factory
        self._market_data = market_data
        self._clock = clock
        self._deadline_seconds = deadline_seconds
        self._integrity = IntegrityTracker()
        self.settlement_delay = settlement_delay
        self.targets = tuple(
            sorted(
                (
                    ScanTarget(
                        instrument_id=target.instrument_id,
                        source=target.source,
                        timeframe=timeframe,
                    )
                    for target in targets
                    for timeframe in timeframes
                ),
                key=lambda target: (
                    str(target.instrument_id),
                    target.source,
                    target.timeframe.value,
                ),
            )
        )

    def now(self) -> datetime:
        return self._clock()

    def market_snapshot(self) -> MarketDataSnapshot:
        providers = self._market_data.statuses()
        candles = self._market_data.candle_status()
        return MarketDataSnapshot(
            captured_at=self._clock(),
            providers=providers,
            candles=candles,
        )

    def integrity_reasons(
        self, result: MarketScanResult, observation: FeedObservation
    ) -> tuple[ScanReason, ...]:
        return self._integrity.assess(result, observation)

    async def scan(self) -> ScanRun:
        started_at = self._clock()
        scan_id = uuid4()
        started_monotonic = perf_counter()
        results: list[MarketScanResult] = []
        processed = 0
        initial_feed: MarketDataSnapshot | None = None
        terminal_reason: ScanReason | None = None
        cancellation: asyncio.CancelledError | None = None
        logger.info(
            "Market scan started",
            extra={"event": "scanner.started", "scan_id": str(scan_id), "count": len(self.targets)},
        )
        try:
            async with asyncio.timeout(self._deadline_seconds):
                initial_feed = self.market_snapshot()
                for target in self.targets:
                    result = await self._read_target(target, started_at, scan_id)
                    results.append(result)
                    processed += 1
                    if perf_counter() - started_monotonic >= self._deadline_seconds:
                        raise TimeoutError
                    await asyncio.sleep(0)
        except TimeoutError:
            terminal_reason = ScanReason.DEADLINE_EXCEEDED
            logger.error(
                "Market scan exceeded its deadline",
                extra={"event": "scanner.deadline_exceeded", "scan_id": str(scan_id)},
            )
        except asyncio.CancelledError as exc:
            terminal_reason = ScanReason.SCAN_CANCELLED
            cancellation = exc
        except Exception as exc:
            terminal_reason = ScanReason.UNEXPECTED_ERROR
            logger.error(
                "Market scan failed",
                extra={
                    "event": "scanner.failed",
                    "scan_id": str(scan_id),
                    "error_type": type(exc).__name__,
                },
            )

        if initial_feed is not None and results:
            try:
                final_feed = self.market_snapshot()
                results = [self._assess(result, initial_feed, final_feed) for result in results]
            except Exception as exc:
                logger.error(
                    "Could not recheck market-data health at the end of the scan",
                    extra={
                        "event": "scanner.feed_recheck_failed",
                        "scan_id": str(scan_id),
                        "error_type": type(exc).__name__,
                    },
                )
                if terminal_reason is None:
                    terminal_reason = ScanReason.UNEXPECTED_ERROR
                results = [
                    result.model_copy(
                        update={
                            "outcome": ScanOutcome.ERROR,
                            "reasons": _unique((*result.reasons, ScanReason.UNEXPECTED_ERROR)),
                        }
                    )
                    for result in results
                ]

        if terminal_reason is None and perf_counter() - started_monotonic >= self._deadline_seconds:
            terminal_reason = ScanReason.DEADLINE_EXCEEDED
            logger.error(
                "Market scan exceeded its deadline",
                extra={"event": "scanner.deadline_exceeded", "scan_id": str(scan_id)},
            )
        if terminal_reason is not None:
            results.extend(
                self._failure(target, started_at, terminal_reason)
                for target in self.targets[len(results) :]
            )
        errors = sum(result.outcome is ScanOutcome.ERROR for result in results)
        if cancellation is not None:
            outcome = ScanRunOutcome.CANCELLED
        elif terminal_reason is not None or errors:
            outcome = (
                ScanRunOutcome.PARTIAL
                if any(result.outcome is not ScanOutcome.ERROR for result in results)
                else ScanRunOutcome.FAILED
            )
        else:
            outcome = ScanRunOutcome.COMPLETED
        duration_ms = (perf_counter() - started_monotonic) * 1000
        run = ScanRun(
            scan_id=scan_id,
            scanner_version=SCANNER_VERSION,
            as_of=started_at,
            started_at=started_at,
            finished_at=self._clock(),
            duration_ms=duration_ms,
            outcome=outcome,
            reasons=(terminal_reason,) if terminal_reason is not None else (),
            expected_count=len(self.targets),
            processed_count=processed,
            ready_count=sum(result.outcome is ScanOutcome.READY for result in results),
            error_count=errors,
            results=tuple(results),
        )
        logger.log(
            logging.INFO if outcome is ScanRunOutcome.COMPLETED else logging.WARNING,
            "Market scan finished",
            extra={
                "event": f"scanner.{outcome.value}",
                "scan_id": str(scan_id),
                "count": processed,
                "duration_ms": round(duration_ms, 2),
            },
        )
        if cancellation is not None:
            raise ScannerRunCancelled(run) from cancellation
        return run

    async def _read_target(
        self, target: ScanTarget, as_of: datetime, scan_id: UUID
    ) -> MarketScanResult:
        expected_open, expected_close = expected_interval(
            as_of, target.timeframe, self.settlement_delay
        )
        try:
            async with self._session_factory() as session, session.begin():
                await session.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                )
                instruments = InstrumentRepository(session)
                instrument = await instruments.get(target.instrument_id)
                if instrument is None:
                    return self._failure(target, as_of, ScanReason.INSTRUMENT_UNKNOWN)
                if not instrument.is_active:
                    return self._failure(target, as_of, ScanReason.INSTRUMENT_INACTIVE)
                if instrument.market_type is not MarketType.CRYPTO_SPOT:
                    return self._failure(target, as_of, ScanReason.UNSUPPORTED_MARKET_TYPE)
                mapping = await instruments.get_provider_mapping(
                    target.instrument_id, target.source
                )
                if mapping is None:
                    return self._failure(target, as_of, ScanReason.MAPPING_MISSING)
                if mapping.instrument_id != target.instrument_id or mapping.source != target.source:
                    return self._failure(target, as_of, ScanReason.MAPPING_MISMATCH)

                inputs: list[OHLCVCandle] = []

                async def record_page(session: AsyncSession, query: CandleQuery) -> CandlePage:
                    page = await query_candles(session, query)
                    inputs.extend(page.candles)
                    return page

                series = await compute_indicators(
                    session,
                    IndicatorQuery(
                        instrument_id=target.instrument_id,
                        source=target.source,
                        timeframe=target.timeframe,
                        start=expected_open,
                        end=expected_close,
                        limit=1,
                    ),
                    fetch_page=record_page,
                )
                selected = [candle for candle in inputs if candle.open_time == expected_open]
                result = MarketScanResult(
                    target=target,
                    instrument=instrument,
                    provider_market=mapping.external_id,
                    expected_open_time=expected_open,
                    expected_close_time=expected_close,
                    outcome=ScanOutcome.UNAVAILABLE,
                    calculation=series.metadata,
                    gaps=series.gaps,
                    input_trace=_input_trace(inputs),
                )
                if not selected and not series.snapshots:
                    return result.model_copy(
                        update={"reasons": (ScanReason.EXPECTED_CANDLE_MISSING,)}
                    )
                if (
                    len(selected) != 1
                    or len(series.snapshots) != 1
                    or series.next_from is not None
                    or series.source != target.source
                ):
                    return result.model_copy(
                        update={
                            "outcome": ScanOutcome.INVALID,
                            "reasons": (ScanReason.INVALID_CANDLE_DATA,),
                        }
                    )
                candle = selected[0]
                indicator = series.snapshots[0]
                if (
                    candle.instrument_id != target.instrument_id
                    or candle.timeframe is not target.timeframe
                    or candle.source != target.source
                    or candle.close_time != expected_close
                    or not candle.is_final
                    or indicator.instrument_id != target.instrument_id
                    or indicator.timeframe is not target.timeframe
                    or indicator.source != target.source
                    or indicator.open_time != expected_open
                    or indicator.close_time != expected_close
                ):
                    return result.model_copy(
                        update={
                            "outcome": ScanOutcome.INVALID,
                            "reasons": (ScanReason.INVALID_CANDLE_DATA,),
                        }
                    )
                reasons = () if indicator.is_complete else (ScanReason.WARMING_UP,)
                return result.model_copy(
                    update={
                        "outcome": classify(reasons, indicator),
                        "reasons": reasons,
                        "candle": candle,
                        "indicators": indicator,
                        "metrics": describe_metrics(candle, indicator),
                    }
                )
        except UnknownInstrumentError:
            return self._failure(target, as_of, ScanReason.INSTRUMENT_UNKNOWN)
        except (IndicatorInputError, ValidationError) as exc:
            self._log_target_error(target, scan_id, "scanner.invalid_data", exc)
            return self._failure(target, as_of, ScanReason.INVALID_CANDLE_DATA)
        except SQLAlchemyError as exc:
            self._log_target_error(target, scan_id, "scanner.database_error", exc)
            return self._failure(target, as_of, ScanReason.DATABASE_ERROR)
        except Exception as exc:
            self._log_target_error(target, scan_id, "scanner.target_error", exc)
            return self._failure(target, as_of, ScanReason.UNEXPECTED_ERROR)

    def _failure(self, target: ScanTarget, as_of: datetime, reason: ScanReason) -> MarketScanResult:
        expected_open, expected_close = expected_interval(
            as_of, target.timeframe, self.settlement_delay
        )
        reasons = (reason,)
        return MarketScanResult(
            target=target,
            expected_open_time=expected_open,
            expected_close_time=expected_close,
            outcome=classify(reasons, None),
            reasons=reasons,
        )

    def _assess(
        self,
        result: MarketScanResult,
        initial: MarketDataSnapshot,
        final: MarketDataSnapshot,
    ) -> MarketScanResult:
        if result.provider_market is None:
            return result
        before, before_reasons, before_warnings = observe_feed(
            result.target,
            result.provider_market,
            result.expected_open_time,
            result.expected_close_time,
            initial,
        )
        after, after_reasons, after_warnings = observe_feed(
            result.target,
            result.provider_market,
            result.expected_open_time,
            result.expected_close_time,
            final,
        )
        reasons = [*result.reasons, *before_reasons, *after_reasons]
        reasons.extend(self.integrity_reasons(result, before))
        reasons.extend(self.integrity_reasons(result, after))
        if result.candle is not None:
            reasons.extend(candle_age_reasons(result.candle.close_time, initial.captured_at))
            reasons.extend(candle_age_reasons(result.candle.close_time, final.captured_at))
        if feed_changed(before, after):
            reasons.append(ScanReason.FEED_CHANGED_DURING_SCAN)
        if result.candle is not None and (
            before.expected_gap is not None or after.expected_gap is not None
        ):
            reasons.append(ScanReason.CANDLE_GAP_CONFLICT)
        if result.candle is None and ScanReason.EXPECTED_CANDLE_MISSING in result.reasons:
            reasons.extend(missing_candle_reasons(before))
            reasons.extend(missing_candle_reasons(after))
            if (
                before.last_finalized_open_time == result.expected_open_time
                or after.last_finalized_open_time == result.expected_open_time
            ):
                reasons.append(ScanReason.FINALIZED_NOT_PERSISTED)
        combined = _unique(reasons)
        return result.model_copy(
            update={
                "outcome": classify(combined, result.indicators),
                "reasons": combined,
                "warnings": _unique((*result.warnings, *before_warnings, *after_warnings)),
                "feed_before": before,
                "feed_after": after,
            }
        )

    @staticmethod
    def _log_target_error(target: ScanTarget, scan_id: UUID, event: str, exc: Exception) -> None:
        logger.error(
            "Market scan target failed",
            extra={
                "event": event,
                "scan_id": str(scan_id),
                "instrument_id": str(target.instrument_id),
                "provider": target.source,
                "timeframe": target.timeframe.value,
                "error_type": type(exc).__name__,
            },
        )
