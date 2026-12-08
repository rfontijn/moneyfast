"""TASK-025E2: the live worker, offline with fakes only. No network, account or credentials."""

import asyncio
import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from app.live_trading.execution import (
    LiveExecutionError,
    LiveSubmissionClosedError,
    Submission,
    SubmissionOutcome,
)
from app.live_trading.history_reconciliation import HistoryScanReport, ScanOutcome
from app.live_trading.reconciliation import ReconciliationReport
from app.live_trading.reconciliation_trigger import ReconciliationTriggerReason
from app.live_trading.worker import LiveWorker, Requester

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
EMPTY = ReconciliationReport(results=())


async def settle(condition: Callable[[], bool] = lambda: False, rounds: int = 200) -> None:
    """Let background tasks run until ``condition`` holds or the rounds are used up."""
    for _ in range(rounds):
        if condition():
            return
        await asyncio.sleep(0)


async def fake_sleep(seconds: float) -> None:
    """Short trigger delays pass at once; the worker's long intervals wait forever."""
    if seconds >= 5:
        await asyncio.Event().wait()
    await asyncio.sleep(0)


class FakeExecution:
    def __init__(self, log: list[str], *, closed: bool = False) -> None:
        self.log = log
        self.closed = closed
        self.recovered: list[UUID] = []
        self.results: dict[UUID, Submission | Exception] = {}

    def require_open(self) -> None:
        if self.closed:
            raise LiveSubmissionClosedError("closed")

    async def recover(self) -> list[UUID]:
        self.log.append("recover")
        return self.recovered

    async def protect_entry(self, entry_id: UUID) -> Submission:
        self.log.append(f"protect:{entry_id}")
        result = self.results.get(
            entry_id, Submission(outcome=SubmissionOutcome.NOT_READY, order_id=entry_id)
        )
        if isinstance(result, Exception):
            raise result
        return result


class FakeLedger:
    def __init__(self, log: list[str]) -> None:
        self.log = log
        self.entries: list[UUID] = []

    async def entries_needing_protection(self) -> list[UUID]:
        self.log.append("entries")
        return list(self.entries)


class FakeReconciler:
    def __init__(self, log: list[str]) -> None:
        self.log = log
        self.error: BaseException | None = None

    async def run_cycle(self) -> ReconciliationReport:
        self.log.append("cycle")
        if self.error is not None:
            raise self.error
        return EMPTY


class FakeStream:
    def __init__(self, requester: Requester, error: Exception | None = None) -> None:
        self.requester = requester
        self.error = error
        self.stopped = False

    async def run(self) -> None:
        self.requester.request(ReconciliationTriggerReason.SUBSCRIBED)
        if self.error is not None:
            raise self.error
        await asyncio.Event().wait()

    async def stop(self) -> None:
        self.stopped = True


class FakeHistory:
    def __init__(self, report: HistoryScanReport | Exception) -> None:
        self.report = report
        self.calls: list[tuple[tuple[str, ...], datetime, datetime]] = []

    async def scan(
        self, markets: Sequence[str], *, start: datetime, end: datetime
    ) -> HistoryScanReport:
        self.calls.append((tuple(markets), start, end))
        if isinstance(self.report, Exception):
            raise self.report
        return self.report


def worker(
    log: list[str],
    *,
    closed: bool = False,
    history: FakeHistory | None = None,
    stream_error: Exception | None = None,
    with_stream: bool = False,
) -> tuple[LiveWorker, FakeExecution, FakeLedger, FakeReconciler, list[FakeStream]]:
    execution, ledger, reconciler = (
        FakeExecution(log, closed=closed),
        FakeLedger(log),
        FakeReconciler(log),
    )
    streams: list[FakeStream] = []

    def stream(requester: Requester) -> FakeStream:
        streams.append(FakeStream(requester, stream_error))
        return streams[-1]

    live = LiveWorker(
        execution=execution,
        ledger=ledger,
        reconciler=reconciler,
        clock=lambda: NOW,
        markets=("BTC-EUR",),
        history=history,
        account_stream=stream if with_stream or stream_error is not None else None,
        sleep=fake_sleep,
    )
    return live, execution, ledger, reconciler, streams


def submitted(entry_id: UUID, outcome: SubmissionOutcome) -> Submission:
    return Submission(outcome=outcome, order_id=entry_id)


@pytest.mark.asyncio
async def test_recovery_runs_first_and_alarms(caplog: pytest.LogCaptureFixture) -> None:
    log: list[str] = []
    live, execution, *_ = worker(log)
    execution.recovered = [uuid4()]
    with caplog.at_level(logging.ERROR):
        assert await live.start() == execution.recovered
    try:
        assert log[0] == "recover"
        assert "LIVE ALARM" in caplog.text
        # The first poll starts a C1 cycle followed by a protection pass.
        await settle(lambda: "entries" in log)
        assert log[1:3] == ["cycle", "entries"]
        with pytest.raises(RuntimeError):
            await live.start()
    finally:
        await live.stop()


@pytest.mark.asyncio
async def test_a_closed_gate_skips_protection_but_still_reconciles() -> None:
    log: list[str] = []
    live, *_ = worker(log, closed=True)
    assert await live.run_cycle() == EMPTY
    assert log == ["cycle"]


@pytest.mark.asyncio
async def test_protection_pass_handles_every_outcome() -> None:
    log: list[str] = []
    live, execution, ledger, *_ = worker(log)
    ready, waiting, hopeless, refused, unknown = (uuid4() for _ in range(5))
    ledger.entries = [ready, waiting, hopeless, refused, unknown]
    execution.results = {
        ready: submitted(ready, SubmissionOutcome.SUBMITTED),
        hopeless: submitted(hopeless, SubmissionOutcome.NOT_PROTECTABLE),
        refused: LiveExecutionError("the entry already has its single protective stop"),
        unknown: submitted(unknown, SubmissionOutcome.UNKNOWN),
    }
    notified: list[str] = []
    live.notify_submission = lambda: notified.append("notified")  # type: ignore[method-assign]
    await live.protect_pending()
    assert [line for line in log if line.startswith("protect:")] == [
        f"protect:{entry}" for entry in ledger.entries
    ]
    # Only a sent, rejected or unknown stop asks for confirmation; refusals never stop the pass.
    assert notified == ["notified", "notified"]

    log.clear()
    await live.protect_pending()
    # An entry that cannot be protected is left for manual review: never asked again.
    assert f"protect:{hopeless}" not in log
    assert f"protect:{waiting}" in log


@pytest.mark.asyncio
async def test_protection_still_runs_when_the_cycle_fails_but_not_on_cancellation() -> None:
    log: list[str] = []
    live, _, _, reconciler, _ = worker(log)
    reconciler.error = RuntimeError("exchange down")
    assert await live.run_cycle() == EMPTY
    assert log == ["cycle", "entries"]

    log.clear()
    reconciler.error = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await live.run_cycle()
    assert log == ["cycle"]


@pytest.mark.asyncio
async def test_submission_notice_requests_a_cycle_and_is_harmless_before_start() -> None:
    log: list[str] = []
    live, *_ = worker(log)
    live.notify_submission()
    assert log == []
    await live.start()
    try:
        await settle(lambda: log.count("cycle") >= 1)
        cycles = log.count("cycle")
        live.notify_submission()
        await settle(lambda: log.count("cycle") > cycles)
        assert log.count("cycle") == cycles + 1
    finally:
        await live.stop()


@pytest.mark.asyncio
async def test_account_stream_triggers_and_its_failure_keeps_polling(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log: list[str] = []
    live, _, _, _, streams = worker(log, with_stream=True)
    await live.start()
    await settle(lambda: "cycle" in log)
    await live.stop()
    assert streams[0].stopped

    log = []
    live, *_ = worker(log, stream_error=RuntimeError("auth rejected"))
    with caplog.at_level(logging.ERROR):
        await live.start()
        await settle(lambda: "account stream stopped" in caplog.text)
    try:
        assert "account stream stopped" in caplog.text
        await settle(lambda: "cycle" in log)
        assert "cycle" in log
    finally:
        await live.stop()


@pytest.mark.asyncio
async def test_history_scan_covers_the_lookback_and_requests_confirmation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    pending = uuid4()
    history = FakeHistory(
        HistoryScanReport(
            outcome=ScanOutcome.COMPLETED_UNCONFIRMED, windows=(), unresolved_orders=(pending,)
        )
    )
    log: list[str] = []
    live, *_ = worker(log, history=history)
    await live.start()
    try:
        await settle(lambda: bool(history.calls) and log.count("cycle") >= 1)
        [(markets, start, end)] = history.calls
        assert markets == ("BTC-EUR",)
        assert (end - start).total_seconds() == 24 * 3600
    finally:
        await live.stop()

    failing = FakeHistory(RuntimeError("history down"))
    live, *_ = worker([], history=failing)
    with caplog.at_level(logging.ERROR):
        await live.start()
        await settle(lambda: bool(failing.calls))
        await live.stop()
    assert "live history scan failed" in caplog.text


@pytest.mark.asyncio
async def test_stop_ends_every_background_task() -> None:
    live, *_ = worker([], history=FakeHistory(RuntimeError("x")), with_stream=True)
    await live.start()
    await settle()
    tasks = list(live._tasks)
    assert len(tasks) == 3
    await live.stop()
    assert all(task.done() for task in tasks)
    # Stopping twice is harmless, and the worker can be asked to notify without effect.
    await live.stop()
    live.notify_submission()


def test_intervals_must_be_positive() -> None:
    log: list[str] = []
    _, execution, ledger, reconciler, _ = worker(log)
    with pytest.raises(ValueError):
        LiveWorker(
            execution=execution,
            ledger=ledger,
            reconciler=reconciler,
            clock=lambda: NOW,
            markets=("BTC-EUR",),
            poll_interval=0,
        )
