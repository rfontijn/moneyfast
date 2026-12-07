"""Coalesced C1 triggers; all cycles are in-memory fakes."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.live_trading.reconciliation import (
    OrderReconciliation,
    ReconciliationOutcome,
    ReconciliationReport,
)
from app.live_trading.reconciliation_trigger import (
    ReconciliationTrigger,
    ReconciliationTriggerReason,
)

pytestmark = pytest.mark.asyncio


def report(
    outcome: ReconciliationOutcome = ReconciliationOutcome.RECONCILED,
) -> ReconciliationReport:
    return ReconciliationReport(results=(OrderReconciliation(order_id=uuid4(), outcome=outcome),))


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 7, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class GateCycle:
    def __init__(self, *reports: ReconciliationReport) -> None:
        self.reports = list(reports)
        self.started: asyncio.Queue[int] = asyncio.Queue()
        self.release_first = asyncio.Event()
        self.active = 0
        self.max_active = 0
        self.calls = 0
        self.cancelled = False

    async def __call__(self) -> ReconciliationReport:
        self.calls += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.started.put_nowait(self.calls)
        try:
            if self.calls == 1 and self.release_first is not None:
                await self.release_first.wait()
            return self.reports.pop(0)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        finally:
            self.active -= 1


async def test_burst_during_cycle_is_one_follow_up_and_report_is_passed_through() -> None:
    first, second = report(), report()
    cycle = GateCycle(first, second)
    received: list[ReconciliationReport] = []
    trigger = ReconciliationTrigger(
        cycle, lambda: datetime(2026, 12, 7, tzinfo=UTC), min_interval=0, on_report=received.append
    )

    trigger.request(ReconciliationTriggerReason.SUBSCRIBED)
    assert await cycle.started.get() == 1
    for _ in range(5):
        trigger.request(ReconciliationTriggerReason.ACCOUNT_EVENT)
    cycle.release_first.set()
    assert await asyncio.wait_for(cycle.started.get(), timeout=1) == 2
    await trigger.stop()

    assert cycle.calls == 2
    assert cycle.max_active == 1
    assert received == [first, second]
    assert trigger.last_report is second


async def test_rate_limit_without_skipped_orders_holds_follow_up_until_cooldown() -> None:
    rate_limited = ReconciliationReport(
        results=(
            OrderReconciliation(order_id=uuid4(), outcome=ReconciliationOutcome.RATE_LIMITED),
        ),
        skipped=(),
    )
    cycle = GateCycle(rate_limited, report())
    clock = FakeClock()
    sleep_started = asyncio.Event()
    release_sleep = asyncio.Event()
    delays: list[float] = []

    async def controlled_sleep(delay: float) -> None:
        delays.append(delay)
        sleep_started.set()
        await release_sleep.wait()
        clock.advance(delay)

    trigger = ReconciliationTrigger(
        cycle,
        clock,
        sleep=controlled_sleep,
        min_interval=0,
        rate_limit_cooldown=30,
    )
    trigger.request(ReconciliationTriggerReason.SUBSCRIBED)
    assert await cycle.started.get() == 1
    trigger.request(ReconciliationTriggerReason.ACCOUNT_EVENT)
    cycle.release_first.set()
    await asyncio.wait_for(sleep_started.wait(), timeout=1)
    assert cycle.calls == 1
    assert delays == [30]
    release_sleep.set()
    assert await asyncio.wait_for(cycle.started.get(), timeout=1) == 2
    await trigger.stop()


async def test_minimum_interval_is_enforced_between_cycle_starts() -> None:
    cycle = GateCycle(report(), report())
    cycle.release_first.set()
    clock = FakeClock()
    delays: list[float] = []

    async def advancing_sleep(delay: float) -> None:
        delays.append(delay)
        clock.advance(delay)
        await asyncio.sleep(0)

    trigger = ReconciliationTrigger(
        cycle, clock, sleep=advancing_sleep, min_interval=5, rate_limit_cooldown=10
    )
    trigger.request(ReconciliationTriggerReason.SUBSCRIBED)
    assert await cycle.started.get() == 1
    trigger.request(ReconciliationTriggerReason.ACCOUNT_EVENT)
    assert await asyncio.wait_for(cycle.started.get(), timeout=1) == 2
    await trigger.stop()

    assert delays == [5]
    assert cycle.max_active == 1


async def test_stop_during_cooldown_cancels_wait_and_drops_follow_up() -> None:
    limited = report(ReconciliationOutcome.RATE_LIMITED)
    cycle = GateCycle(limited, report())
    sleep_started = asyncio.Event()
    release_sleep = asyncio.Event()

    async def held_sleep(_: float) -> None:
        sleep_started.set()
        await release_sleep.wait()

    trigger = ReconciliationTrigger(
        cycle,
        lambda: datetime(2026, 12, 7, tzinfo=UTC),
        sleep=held_sleep,
        min_interval=0,
        rate_limit_cooldown=10,
    )
    trigger.request(ReconciliationTriggerReason.SUBSCRIBED)
    assert await cycle.started.get() == 1
    trigger.request(ReconciliationTriggerReason.ACCOUNT_EVENT)
    cycle.release_first.set()
    await asyncio.wait_for(sleep_started.wait(), timeout=1)

    await trigger.stop()

    assert cycle.calls == 1
    assert trigger.pending_reasons == frozenset()


async def test_stop_cancels_active_cycle_and_discards_pending_requests() -> None:
    cycle = GateCycle(report(), report())
    trigger = ReconciliationTrigger(
        cycle, lambda: datetime(2026, 12, 7, tzinfo=UTC), min_interval=0
    )
    trigger.request(ReconciliationTriggerReason.SUBSCRIBED)
    assert await cycle.started.get() == 1
    trigger.request(ReconciliationTriggerReason.ACCOUNT_EVENT)

    await trigger.stop()

    assert cycle.cancelled
    assert cycle.calls == 1
    assert trigger.pending_reasons == frozenset()
