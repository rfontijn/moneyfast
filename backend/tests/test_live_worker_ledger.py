"""TASK-025E2: the worker's protection pass on the real ledger and execution service.

Runs on the isolated PostgreSQL schema of ``test_live_ledger`` and is skipped without
TEST_DATABASE_URL. The exchange is a fake writer; no live account or credentials are used.
"""

from datetime import datetime, timedelta

import pytest
from test_live_execution import FakeTerms, FakeWriter
from test_live_execution import verified as open_gate_fixture
from test_live_ledger import NOW, OPERATOR_ID, D, Sessions
from test_live_ledger import live_database as isolated_live_database
from test_live_operator import live_terms
from test_live_operator_ledger import filled_entry, submitted_stop
from test_paper_trading_service import make_limits

from app.live_trading.execution import LiveExecutionConfig, LiveExecutionService
from app.live_trading.models import TriggerReference
from app.live_trading.reconciliation import ReconciliationReport
from app.live_trading.service import LiveTradingLedger
from app.live_trading.worker import LiveWorker
from app.risk import RiskEngine

live_database = isolated_live_database
verified = open_gate_fixture


class NoCycle:
    async def run_cycle(self) -> ReconciliationReport:
        return ReconciliationReport(results=())


def protection_worker(
    ledger: LiveTradingLedger, writer: FakeWriter, at: datetime = NOW
) -> LiveWorker:
    execution = LiveExecutionService(
        ledger,
        writer,
        FakeTerms(live_terms(at=at)),
        RiskEngine(make_limits()),
        lambda: at,
        config=LiveExecutionConfig(enabled=True, operator_id=OPERATOR_ID),
    )
    return LiveWorker(
        execution=execution,
        ledger=ledger,
        reconciler=NoCycle(),
        clock=lambda: at,
        markets=("BTC-EUR",),
    )


@pytest.mark.asyncio
async def test_only_open_positions_without_any_stop_need_protection(
    live_database: Sessions,
) -> None:
    ledger, entry, approval = await filled_entry(live_database)
    assert await ledger.entries_needing_protection() == [entry.id]
    await submitted_stop(ledger, entry, approval)
    assert await ledger.entries_needing_protection() == []


@pytest.mark.asyncio
async def test_worker_places_exactly_one_stop_for_the_filled_entry(
    live_database: Sessions, verified: None
) -> None:
    ledger, entry, approval = await filled_entry(live_database)
    writer = FakeWriter([])
    live = protection_worker(ledger, writer)
    await live.protect_pending()
    [stop] = writer.stops
    assert (stop.market, stop.amount, stop.trigger_price) == ("BTC-EUR", D("1"), D("50"))
    assert stop.trigger_reference is TriggerReference.LAST_TRADE
    assert stop.operator_id == OPERATOR_ID
    await live.protect_pending()
    assert len(writer.stops) == 1
    assert await ledger.entries_needing_protection() == []


@pytest.mark.asyncio
async def test_closed_gate_sends_no_stop(live_database: Sessions) -> None:
    ledger, _, _ = await filled_entry(live_database)
    writer = FakeWriter([])
    await protection_worker(ledger, writer).protect_pending()
    assert writer.stops == []


@pytest.mark.asyncio
async def test_after_the_deadline_the_worker_alarms_once_and_sends_nothing(
    live_database: Sessions, verified: None, caplog: pytest.LogCaptureFixture
) -> None:
    ledger, entry, _ = await filled_entry(live_database)
    writer = FakeWriter([])
    late = NOW + timedelta(minutes=31)
    live = protection_worker(ledger, writer, at=late)
    await live.protect_pending()
    await live.protect_pending()
    assert writer.stops == []
    assert caplog.text.count("LIVE ALARM") == 1
    assert await ledger.entries_needing_protection() == [entry.id]
