"""TASK-025D1: offline live execution with a fake exchange writer only.

No test uses a live account, real credentials or network access. Ledger tests use the
isolated PostgreSQL schema of ``test_live_ledger`` and are skipped without TEST_DATABASE_URL.
"""

import asyncio
import logging
import os
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from test_live_ledger import (
    NOW,
    OPERATOR_ID,
    D,
    Sessions,
    armed,
    load_migration,
    snapshot,
    terms,
)
from test_live_ledger import live_database as isolated_live_database
from test_risk_engine import T0, make_input, make_limits, revised

from app.infrastructure.persistence.live_records import (
    LiveIncidentRecord,
    LiveOrderRecord,
    LiveReservationRecord,
    LiveStateRecord,
)
from app.live_trading import limits
from app.live_trading.exchange import (
    EntryPlacement,
    ExchangeOrderWriter,
    StopPlacement,
    SubmitOutcome,
    SubmitResult,
)
from app.live_trading.execution import (
    ExecutionLedger,
    LiveExecutionConfig,
    LiveExecutionError,
    LiveExecutionService,
    Submission,
    SubmissionOutcome,
)
from app.live_trading.models import (
    EntryOrderSpec,
    ExchangeStatus,
    FillSource,
    IncidentType,
    LiveAllocationPolicy,
    LiveApproval,
    LiveFill,
    LiveMarketTerms,
    LiveOrder,
    OrderRole,
    OrderStatus,
    ProtectionView,
    TriggerReference,
)
from app.live_trading.rules import (
    entry_term_problems,
    fits_decimals,
    is_step_multiple,
    stop_term_problems,
)
from app.live_trading.service import LiveLedgerError, LiveTradingLedger
from app.risk import RiskAssessmentInput, RiskEngine
from app.risk.binding import risk_binding_hash

live_database = isolated_live_database

ACCEPTED = SubmitResult(outcome=SubmitOutcome.ACCEPTED, exchange_order_id="order-1")
UNKNOWN_RESULTS = {
    "unknown": SubmitResult(outcome=SubmitOutcome.UNKNOWN),
    "duplicate_client_id_220": SubmitResult(
        outcome=SubmitOutcome.REJECTED, http_status=400, error_code=220
    ),
    "timeout_109": SubmitResult(outcome=SubmitOutcome.REJECTED, http_status=503, error_code=109),
    "rate_limited_429": SubmitResult(
        outcome=SubmitOutcome.REJECTED, http_status=429, error_code=105
    ),
    "other_400": SubmitResult(outcome=SubmitOutcome.REJECTED, http_status=400, error_code=203),
}


# Builders.


def market_terms(market: str = "BTC-EUR", at: datetime = T0, **changes: Any) -> LiveMarketTerms:
    values: dict[str, Any] = {
        "market": market,
        "observed_at": at,
        "trading": True,
        "tick_size": D("0.01"),
        "quantity_decimals": 8,
        "min_base": D("0.0001"),
        "min_quote": D("5"),
        "order_types": frozenset({"limit", "stop_loss"}),
    }
    return LiveMarketTerms(**(values | changes))


def risk_input(**changes: Any) -> RiskAssessmentInput:
    """The eligible risk input of ``test_risk_engine``: entry 100, stop 90, quantity 10."""
    return make_input(**changes)


def exec_terms(**changes: Any) -> tuple[LiveApproval, EntryOrderSpec]:
    """Approval and entry matching ``risk_input()``, approved at T0."""
    values: dict[str, Any] = {
        "proposal_hash": uuid4().hex * 2,
        "approved_by": "operator",
        "operator_id": OPERATOR_ID,
        "market": "BTC-EUR",
        "amount": D("0.5"),
        "max_limit_price": D("101"),
        "max_total_cost": D("51"),
        "stop_trigger": D("90"),
        "trigger_reference": TriggerReference.LAST_TRADE,
        "take_profit": D("120"),
        "risk_binding_hash": "a" * 64,
        "risk_evaluated_at": T0,
        "max_protect_base": D("0.5"),
        "protection_deadline": T0 + timedelta(minutes=30),
        "expires_at": T0 + timedelta(minutes=2),
        "approved_at": T0,
    }
    approval = LiveApproval(**(values | changes))
    spec = EntryOrderSpec(
        id=uuid4(),
        client_order_id=uuid4(),
        market=approval.market,
        amount=approval.amount,
        limit_price=D("100.5"),
        max_taker_fee_rate=D("0.0025"),
    )
    return approval, spec


class FakeWriter:
    """Records each placement. Has no other method than the two of the protocol."""

    def __init__(
        self,
        log: list[str],
        result: SubmitResult = ACCEPTED,
        error: BaseException | None = None,
    ) -> None:
        self.log = log
        self.result = result
        self.error = error
        self.entries: list[EntryPlacement] = []
        self.stops: list[StopPlacement] = []

    async def place_fok_entry(self, placement: EntryPlacement) -> SubmitResult:
        self.log.append("place_fok_entry")
        self.entries.append(placement)
        if self.error is not None:
            raise self.error
        return self.result

    async def place_protective_stop(self, placement: StopPlacement) -> SubmitResult:
        self.log.append("place_protective_stop")
        self.stops.append(placement)
        if self.error is not None:
            raise self.error
        return self.result


class FakeTerms:
    def __init__(self, terms: LiveMarketTerms | None = None) -> None:
        self.terms = terms or market_terms()

    async def market_terms(self, market: str) -> LiveMarketTerms:
        return self.terms


class FakeLedger:
    """Records the workflow's ledger calls in the shared log."""

    def __init__(
        self,
        log: list[str],
        *,
        cap: Decimal | None = D("100"),
        view: ProtectionView | None = None,
    ) -> None:
        self.log = log
        self.cap = cap
        self.view = view
        self.risk_hash: str | None = None
        self.required_cap: Decimal | None = None
        self.stop: LiveOrder | None = None

    async def allocation_policy(self) -> LiveAllocationPolicy | None:
        self.log.append("allocation_policy")
        return None if self.cap is None else LiveAllocationPolicy(cap_quote=self.cap)

    async def reserve_entry(
        self,
        approval: LiveApproval,
        order_spec: EntryOrderSpec,
        now: datetime,
        *,
        risk_hash: str | None = None,
        required_cap: Decimal | None = None,
        proposal_id: UUID | None = None,
    ) -> LiveOrder:
        self.log.append("reserve_entry")
        self.risk_hash, self.required_cap = risk_hash, required_cap
        return LiveOrder(
            id=order_spec.id,
            client_order_id=order_spec.client_order_id,
            market=order_spec.market,
            role=OrderRole.ENTRY,
            side="buy",
            order_type="limit",
            time_in_force="FOK",
            amount=order_spec.amount,
            limit_price=order_spec.limit_price,
            approval_hash=approval.proposal_hash,
            risk_hash=risk_hash,
            status=OrderStatus.PREPARED,
            created_at=now,
            updated_at=now,
        )

    async def protection_view(self, entry_id: UUID) -> ProtectionView | None:
        self.log.append("protection_view")
        return self.view

    async def register_protective_stop(self, order: LiveOrder, now: datetime) -> None:
        self.log.append("register_protective_stop")
        self.stop = order

    async def mark_submitting(self, order_id: UUID, now: datetime) -> None:
        self.log.append("mark_submitting")

    async def mark_unknown(self, order_id: UUID, now: datetime) -> None:
        self.log.append("mark_unknown")

    async def mark_rejected(self, order_id: UUID, now: datetime) -> None:
        self.log.append("mark_rejected")

    async def recover_submitting(self, now: datetime) -> list[UUID]:
        self.log.append("recover_submitting")
        return []


class FakeReconciler:
    def __init__(self, log: list[str], error: Exception | None = None) -> None:
        self.log = log
        self.error = error

    async def run_cycle(self) -> Any:
        self.log.append("run_cycle")
        if self.error is not None:
            raise self.error


def service(
    ledger: Any,
    writer: FakeWriter,
    *,
    clock: Callable[[], datetime] = lambda: T0,
    terms_provider: FakeTerms | None = None,
    enabled: bool = True,
    reconciler: Any = None,
) -> LiveExecutionService:
    return LiveExecutionService(
        ledger,
        writer,
        terms_provider or FakeTerms(),
        RiskEngine(make_limits()),
        clock,
        config=LiveExecutionConfig(enabled=enabled, operator_id=OPERATOR_ID),
        reconciler=reconciler,
    )


@pytest.fixture
def verified(monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the code-level gate for this test only; production keeps it closed."""
    monkeypatch.setattr(limits, "LIVE_ORDER_SUBMISSION_VERIFIED", True)


def protection_view(
    *,
    status: OrderStatus = OrderStatus.FILLED,
    net: str | None = "0.4985",
    settled: bool = True,
    has_stop: bool = False,
    **approval_changes: Any,
) -> ProtectionView:
    approval, spec = exec_terms(**approval_changes)
    entry = LiveOrder(
        id=spec.id,
        client_order_id=spec.client_order_id,
        market=spec.market,
        exchange_order_id="order-1",
        role=OrderRole.ENTRY,
        side="buy",
        order_type="limit",
        time_in_force="FOK",
        amount=spec.amount,
        limit_price=spec.limit_price,
        approval_hash=approval.proposal_hash,
        status=status,
        created_at=T0,
        updated_at=T0,
    )
    return ProtectionView(
        entry=entry,
        approval=approval,
        net_base=None if net is None else D(net),
        has_stop=has_stop,
        fills_settled=settled,
    )


# Contracts and pure rules.


def ledger_satisfies_the_execution_protocol(ledger: LiveTradingLedger) -> ExecutionLedger:
    """Checked by mypy: the real ledger offers every operation the workflow uses."""
    return ledger


def test_gate_constants_are_closed_and_fixed() -> None:
    assert limits.LIVE_ORDER_SUBMISSION_VERIFIED is False
    assert limits.LIVE_CAP_EUR == D("100")
    assert limits.DEFINITIVE_REJECTION_CODES == frozenset({205, 216})


def test_writer_offers_only_the_entry_and_the_single_stop() -> None:
    public = {name for name in vars(ExchangeOrderWriter) if not name.startswith("_")}
    assert public == {"place_fok_entry", "place_protective_stop"}
    assert "cod_group_id" not in EntryPlacement.model_fields
    assert "cod_group_id" not in StopPlacement.model_fields


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"expires_at": T0 + timedelta(seconds=121)}, "validity exceeds"),
        ({"risk_evaluated_at": T0 + timedelta(seconds=1)}, "must precede"),
        ({"protection_deadline": T0 + timedelta(minutes=2)}, "must follow"),
        ({"protection_deadline": T0 + timedelta(minutes=31)}, "maximum window"),
        ({"max_protect_base": D("0.6")}, "cannot exceed"),
        ({"operator_id": 0}, "greater than or equal"),
        ({"risk_binding_hash": "A" * 64}, "pattern"),
    ],
)
def test_approval_bounds_validity_binding_and_protection(
    changes: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        exec_terms(**changes)


def test_operator_id_must_be_an_integer() -> None:
    approval, _ = exec_terms()
    with pytest.raises(ValidationError):
        LiveApproval.model_validate({**approval.model_dump(), "operator_id": "7"})


def test_only_entries_carry_a_risk_hash() -> None:
    view = protection_view()
    assert view.entry.model_copy(update={"risk_hash": "b" * 64}).risk_hash == "b" * 64
    stop = {
        **view.entry.model_dump(),
        "role": OrderRole.PROTECTIVE_STOP,
        "side": "sell",
        "order_type": "stop_loss",
        "time_in_force": None,
        "limit_price": None,
        "approval_hash": None,
        "entry_id": uuid4(),
        "trigger_price": D("90"),
        "trigger_reference": TriggerReference.LAST_TRADE,
        "risk_hash": "b" * 64,
    }
    with pytest.raises(ValidationError):
        LiveOrder.model_validate(stop)


@pytest.mark.parametrize(
    ("result", "definitive"),
    [
        (SubmitResult(outcome=SubmitOutcome.REJECTED, http_status=400, error_code=205), True),
        (SubmitResult(outcome=SubmitOutcome.REJECTED, http_status=400, error_code=216), True),
        *((result, False) for result in UNKNOWN_RESULTS.values()),
        (SubmitResult(outcome=SubmitOutcome.REJECTED, http_status=404, error_code=216), False),
        (ACCEPTED, False),
    ],
)
def test_only_http_400_with_allow_listed_codes_is_definitive(
    result: SubmitResult, definitive: bool
) -> None:
    assert result.definitively_rejected is definitive


@pytest.mark.parametrize(
    "values",
    [
        {"outcome": SubmitOutcome.ACCEPTED},
        {"outcome": SubmitOutcome.UNKNOWN, "exchange_order_id": "order-1"},
        {"outcome": SubmitOutcome.REJECTED, "http_status": 400},
    ],
)
def test_submit_results_are_consistent(values: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SubmitResult(**values)


def test_precision_checks_never_round() -> None:
    assert is_step_multiple(D("100.05"), D("0.05"))
    assert not is_step_multiple(D("100.04"), D("0.05"))
    assert fits_decimals(D("0.12345678"), 8)
    assert fits_decimals(D("1.2000000000"), 1)
    assert fits_decimals(D("1E+2"), 0)
    assert not fits_decimals(D("0.123456789"), 8)


def test_entry_terms_that_fit_exactly_have_no_problems() -> None:
    approval, spec = exec_terms()
    assert entry_term_problems(approval, spec, market_terms()) == ()


@pytest.mark.parametrize(
    ("terms_changes", "spec_changes", "problem"),
    [
        ({"trading": False}, {}, "market_not_trading"),
        ({"order_types": frozenset({"limit"})}, {}, "stop_loss_not_supported"),
        ({"order_types": frozenset({"stop_loss"})}, {}, "limit_not_supported"),
        ({"tick_size": D("1")}, {}, "limit_price_not_on_tick"),
        ({}, {"amount": D("0.123456789")}, "amount_precision"),
        ({"min_quote": D("60")}, {}, "entry_below_min_quote"),
        ({"min_base": D("0.5")}, {}, "stop_below_min_base"),
        # 0.49875 * 90 = 44.89 < 2 * 25.
        ({"min_quote": D("25")}, {}, "stop_below_min_quote_margin"),
        ({"market": "ETH-EUR"}, {}, "market_mismatch"),
    ],
)
def test_entry_terms_fail_closed(
    terms_changes: dict[str, Any], spec_changes: dict[str, Any], problem: str
) -> None:
    approval, spec = exec_terms()
    spec = spec.model_copy(update=spec_changes)
    assert problem in entry_term_problems(approval, spec, market_terms(**terms_changes))


@pytest.mark.parametrize(
    ("net", "problem"),
    [
        ("0.498500001", "net_amount_not_representable"),
        ("0.6", "above_approved_protection"),
        ("0.00005", "stop_below_min_base"),
        ("0", "no_position"),
    ],
)
def test_stop_must_cover_exactly_the_net_position(net: str, problem: str) -> None:
    approval, _ = exec_terms()
    assert stop_term_problems(D("0.4985"), approval, market_terms()) == ()
    assert problem in stop_term_problems(D(net), approval, market_terms())


def test_risk_binding_hash_is_deterministic_and_input_sensitive() -> None:
    engine = RiskEngine(make_limits())
    data = risk_input()
    digest = risk_binding_hash(data, engine.assess(data))
    assert digest == risk_binding_hash(risk_input(), engine.assess(risk_input()))
    changed = revised(data, evaluated_at=T0 + timedelta(seconds=1))
    assert risk_binding_hash(changed, engine.assess(changed)) != digest
    assert len(digest) == 64


# Execution workflow with a fake ledger.


@pytest.mark.asyncio
async def test_gate_is_closed_by_default_and_nothing_is_touched() -> None:
    log: list[str] = []
    approval, spec = exec_terms()
    with pytest.raises(LiveExecutionError, match="not verified"):
        await service(FakeLedger(log), FakeWriter(log)).submit_entry(approval, spec, risk_input())
    with pytest.raises(LiveExecutionError, match="not verified"):
        await service(FakeLedger(log), FakeWriter(log)).protect_entry(spec.id)
    assert log == []


@pytest.mark.asyncio
async def test_verification_flag_alone_does_not_enable_execution(verified: None) -> None:
    log: list[str] = []
    approval, spec = exec_terms()
    with pytest.raises(LiveExecutionError, match="not enabled"):
        await service(FakeLedger(log), FakeWriter(log), enabled=False).submit_entry(
            approval, spec, risk_input()
        )
    assert log == []


@pytest.mark.asyncio
async def test_accepted_entry_reserves_marks_submitting_and_sends_once(verified: None) -> None:
    log: list[str] = []
    ledger, writer = FakeLedger(log), FakeWriter(log)
    approval, spec = exec_terms()
    data = risk_input()

    result = await service(ledger, writer, reconciler=FakeReconciler(log)).submit_entry(
        approval, spec, data
    )

    assert result == Submission(outcome=SubmissionOutcome.SUBMITTED, order_id=spec.id)
    assert log == [
        "allocation_policy",
        "reserve_entry",
        "mark_submitting",
        "place_fok_entry",
        "run_cycle",
    ]
    assert writer.entries == [
        EntryPlacement(
            market="BTC-EUR",
            client_order_id=spec.client_order_id,
            operator_id=OPERATOR_ID,
            amount=D("0.5"),
            limit_price=D("100.5"),
        )
    ]
    assert writer.entries[0].time_in_force == "FOK"
    assert ledger.required_cap == D("100")
    assert ledger.risk_hash == risk_binding_hash(data, RiskEngine(make_limits()).assess(data))


@pytest.mark.asyncio
async def test_reconciliation_failure_does_not_change_an_accepted_submission(
    verified: None,
) -> None:
    log: list[str] = []
    approval, spec = exec_terms()
    reconciler = FakeReconciler(log, error=RuntimeError("down"))
    result = await service(FakeLedger(log), FakeWriter(log), reconciler=reconciler).submit_entry(
        approval, spec, risk_input()
    )
    assert result.outcome == SubmissionOutcome.SUBMITTED
    assert "mark_unknown" not in log


@pytest.mark.asyncio
async def test_definitive_rejection_is_recorded_as_rejected(verified: None) -> None:
    log: list[str] = []
    rejected = SubmitResult(outcome=SubmitOutcome.REJECTED, http_status=400, error_code=216)
    approval, spec = exec_terms()
    result = await service(FakeLedger(log), FakeWriter(log, rejected)).submit_entry(
        approval, spec, risk_input()
    )
    assert result.outcome == SubmissionOutcome.REJECTED
    assert log[-2:] == ["place_fok_entry", "mark_rejected"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(UNKNOWN_RESULTS))
async def test_every_other_result_is_unknown_without_retry(verified: None, name: str) -> None:
    log: list[str] = []
    approval, spec = exec_terms()
    result = await service(FakeLedger(log), FakeWriter(log, UNKNOWN_RESULTS[name])).submit_entry(
        approval, spec, risk_input()
    )
    assert result.outcome == SubmissionOutcome.UNKNOWN
    assert log.count("place_fok_entry") == 1
    assert log[-2:] == ["place_fok_entry", "mark_unknown"]


@pytest.mark.asyncio
async def test_writer_exception_is_unknown_and_logged(
    verified: None, caplog: pytest.LogCaptureFixture
) -> None:
    log: list[str] = []
    approval, spec = exec_terms()
    writer = FakeWriter(log, error=TimeoutError("timed out"))
    result = await service(FakeLedger(log), writer).submit_entry(approval, spec, risk_input())
    assert result.outcome == SubmissionOutcome.UNKNOWN
    assert log[-2:] == ["place_fok_entry", "mark_unknown"]
    assert "live order submission failed" in caplog.text


@pytest.mark.asyncio
async def test_cancellation_during_the_send_marks_unknown_and_propagates(verified: None) -> None:
    log: list[str] = []
    approval, spec = exec_terms()
    writer = FakeWriter(log, error=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await service(FakeLedger(log), writer).submit_entry(approval, spec, risk_input())
    assert log[-2:] == ["place_fok_entry", "mark_unknown"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("approval_changes", "data_changes", "terms_changes", "cap", "clock_offset", "message"),
    [
        ({"operator_id": 8}, {}, {}, D("100"), 0, "operatorId"),
        ({}, {}, {}, D("100"), 120, "not valid now"),
        ({}, {}, {}, D("99"), 0, "required cap"),
        ({}, {}, {}, None, 0, "required cap"),
        ({}, {}, {"tick_size": D("1")}, D("100"), 0, "limit_price_not_on_tick"),
        ({}, {}, {"observed_at": T0 - timedelta(seconds=61)}, D("100"), 0, "market terms"),
        ({}, {}, {"market": "ETH-EUR"}, D("100"), 0, "market terms"),
        ({}, {"evaluated_at": T0 - timedelta(seconds=6)}, {}, D("100"), 0, "not fresh"),
        ({"stop_trigger": D("89")}, {}, {}, D("100"), 0, "below the assessed stop"),
        (
            {"amount": D("11"), "max_protect_base": D("11"), "max_total_cost": D("1200")},
            {},
            {},
            D("100"),
            0,
            "exceeds the assessed quantity",
        ),
        (
            {"max_limit_price": D("99.95"), "stop_trigger": D("90")},
            {},
            {},
            D("100"),
            0,
            "exceeds the approved limit",
        ),
    ],
)
async def test_preconditions_fail_closed_before_any_reservation(
    verified: None,
    approval_changes: dict[str, Any],
    data_changes: dict[str, Any],
    terms_changes: dict[str, Any],
    cap: Decimal | None,
    clock_offset: int,
    message: str,
) -> None:
    log: list[str] = []
    approval, spec = exec_terms(**approval_changes)
    if "max_limit_price" in approval_changes:
        spec = spec.model_copy(update={"limit_price": D("99.95")})
    run = service(
        FakeLedger(log, cap=cap),
        FakeWriter(log),
        clock=lambda: T0 + timedelta(seconds=clock_offset),
        terms_provider=FakeTerms(market_terms(**terms_changes)),
    )
    data = risk_input()
    data = revised(data, **data_changes) if data_changes else data
    with pytest.raises(LiveExecutionError, match=message):
        await run.submit_entry(approval, spec, data)
    assert "reserve_entry" not in log
    assert "place_fok_entry" not in log


@pytest.mark.asyncio
async def test_ineligible_risk_assessment_blocks_submission(verified: None) -> None:
    log: list[str] = []
    approval, spec = exec_terms()
    data = risk_input()
    data = revised(data, portfolio=revised(data.portfolio, open_positions=5))
    with pytest.raises(LiveExecutionError, match="not eligible"):
        await service(FakeLedger(log), FakeWriter(log)).submit_entry(approval, spec, data)
    assert "reserve_entry" not in log


# Protection workflow with a fake ledger.


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [OrderStatus.FILLED, OrderStatus.EXPIRED])
async def test_single_stop_covers_exactly_the_net_position(
    verified: None, status: OrderStatus
) -> None:
    log: list[str] = []
    view = protection_view(status=status)
    ledger, writer = FakeLedger(log, view=view), FakeWriter(log)

    result = await service(ledger, writer).protect_entry(view.entry.id)

    assert result.outcome == SubmissionOutcome.SUBMITTED
    assert log == [
        "protection_view",
        "register_protective_stop",
        "mark_submitting",
        "place_protective_stop",
    ]
    assert ledger.stop is not None
    assert writer.stops == [
        StopPlacement(
            market="BTC-EUR",
            client_order_id=ledger.stop.client_order_id,
            operator_id=OPERATOR_ID,
            amount=D("0.4985"),
            trigger_price=D("90"),
            trigger_reference=TriggerReference.LAST_TRADE,
        )
    ]
    assert ledger.stop.amount == D("0.4985")
    assert writer.entries == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("view", "outcome"),
    [
        (protection_view(net=None), SubmissionOutcome.NOT_READY),
        (protection_view(settled=False), SubmissionOutcome.NOT_READY),
        (protection_view(status=OrderStatus.SUBMITTING), SubmissionOutcome.NOT_READY),
        (protection_view(net="0.498500001"), SubmissionOutcome.NOT_PROTECTABLE),
        (protection_view(net="0.6"), SubmissionOutcome.NOT_PROTECTABLE),
    ],
)
async def test_unconfirmed_or_unrepresentable_position_sends_nothing(
    verified: None, view: ProtectionView, outcome: SubmissionOutcome
) -> None:
    log: list[str] = []
    result = await service(FakeLedger(log, view=view), FakeWriter(log)).protect_entry(view.entry.id)
    assert result.outcome == outcome
    assert log == ["protection_view"]


@pytest.mark.asyncio
async def test_protection_after_the_deadline_raises_an_alarm(
    verified: None, caplog: pytest.LogCaptureFixture
) -> None:
    log: list[str] = []
    view = protection_view()
    run = service(
        FakeLedger(log, view=view),
        FakeWriter(log),
        clock=lambda: view.approval.protection_deadline,
    )
    with caplog.at_level(logging.ERROR):
        result = await run.protect_entry(view.entry.id)
    assert result.outcome == SubmissionOutcome.NOT_PROTECTABLE
    assert result.problems == ("protection_deadline_passed",)
    assert "LIVE ALARM" in caplog.text
    assert log == ["protection_view"]


@pytest.mark.asyncio
async def test_existing_stop_is_never_followed_by_a_second(verified: None) -> None:
    log: list[str] = []
    view = protection_view(has_stop=True)
    with pytest.raises(LiveExecutionError, match="single protective stop"):
        await service(FakeLedger(log, view=view), FakeWriter(log)).protect_entry(view.entry.id)
    assert "place_protective_stop" not in log


@pytest.mark.asyncio
async def test_stop_timeout_is_unknown_without_a_second_attempt(verified: None) -> None:
    log: list[str] = []
    view = protection_view()
    writer = FakeWriter(log, error=TimeoutError())
    result = await service(FakeLedger(log, view=view), writer).protect_entry(view.entry.id)
    assert result.outcome == SubmissionOutcome.UNKNOWN
    assert log.count("place_protective_stop") == 1
    assert log[-1] == "mark_unknown"


@pytest.mark.asyncio
async def test_recovery_is_available_without_opening_the_gate() -> None:
    log: list[str] = []
    assert await service(FakeLedger(log), FakeWriter(log), enabled=False).recover() == []
    assert log == ["recover_submitting"]


# Ledger and workflow against the isolated PostgreSQL schema.


def at_t0() -> datetime:
    return T0


async def block_reasons(sessions: Sessions) -> list[str]:
    async with sessions() as session:
        return list((await session.get_one(LiveStateRecord, 1)).block_reasons)


async def stored(sessions: Sessions, order_id: UUID) -> LiveOrderRecord:
    async with sessions() as session:
        return await session.get_one(LiveOrderRecord, order_id)


async def reservation(sessions: Sessions, entry_id: UUID) -> tuple[str, Decimal]:
    async with sessions() as session:
        row = await session.get_one(LiveReservationRecord, entry_id)
        return row.status, row.reserved_quote


@pytest.mark.asyncio
async def test_concurrent_submissions_of_one_approval_send_exactly_one_order(
    live_database: Sessions, verified: None
) -> None:
    log: list[str] = []
    ledger = await armed(live_database, at_t0)
    writer = FakeWriter(log)
    run = service(ledger, writer)
    approval, first = exec_terms()
    second = first.model_copy(update={"id": uuid4(), "client_order_id": uuid4()})

    results = await asyncio.gather(
        run.submit_entry(approval, first, risk_input()),
        run.submit_entry(approval, second, risk_input()),
        return_exceptions=True,
    )

    assert sum(isinstance(item, Submission) for item in results) == 1
    assert sum(isinstance(item, LiveLedgerError) for item in results) == 1
    assert len(writer.entries) == 1
    submitted = next(item for item in results if isinstance(item, Submission))
    assert submitted.order_id is not None
    order = await stored(live_database, submitted.order_id)
    assert order.status == "submitting"
    assert order.risk_hash is not None


@pytest.mark.asyncio
async def test_definitive_rejection_releases_entry_and_later_evidence_conflicts(
    live_database: Sessions, verified: None
) -> None:
    log: list[str] = []
    ledger = await armed(live_database, at_t0)
    rejected = SubmitResult(outcome=SubmitOutcome.REJECTED, http_status=400, error_code=216)
    approval, spec = exec_terms()

    result = await service(ledger, FakeWriter(log, rejected)).submit_entry(
        approval, spec, risk_input()
    )

    assert result.outcome == SubmissionOutcome.REJECTED
    assert (await stored(live_database, spec.id)).status == "rejected"
    assert await reservation(live_database, spec.id) == ("released", D("0"))
    assert await block_reasons(live_database) == []
    assert await ledger.orders_requiring_reconciliation() == []
    order = await ledger.order_by_client_id(spec.client_order_id)
    assert order is not None
    # An exchange order that claims the rejected client ID contradicts the rejection.
    await snapshot(ledger, order, ExchangeStatus.NEW, at=T0 + timedelta(seconds=1))
    assert IncidentType.ORDER_CONFLICT in await block_reasons(live_database)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["unknown", "duplicate_client_id_220", "timeout_109"])
async def test_unknown_entry_holds_reservation_and_blocks(
    live_database: Sessions, verified: None, name: str
) -> None:
    log: list[str] = []
    ledger = await armed(live_database, at_t0)
    approval, spec = exec_terms()

    result = await service(ledger, FakeWriter(log, UNKNOWN_RESULTS[name])).submit_entry(
        approval, spec, risk_input()
    )

    assert result.outcome == SubmissionOutcome.UNKNOWN
    assert (await stored(live_database, spec.id)).status == "unknown"
    assert await reservation(live_database, spec.id) == ("held", D("50.38"))
    assert await block_reasons(live_database) == [IncidentType.UNKNOWN_SUBMIT]
    assert log.count("place_fok_entry") == 1


@pytest.mark.asyncio
async def test_recovery_turns_every_submitting_order_unknown(live_database: Sessions) -> None:
    ledger = await armed(live_database)
    approval, spec = terms()
    order = await ledger.reserve_entry(approval, spec, NOW)
    await ledger.mark_submitting(order.id, NOW)

    assert await ledger.recover_submitting(NOW) == [order.id]
    assert await ledger.recover_submitting(NOW) == []
    assert (await stored(live_database, order.id)).status == "unknown"
    assert await reservation(live_database, order.id) == ("held", D("60.06"))
    assert await block_reasons(live_database) == [IncidentType.UNKNOWN_SUBMIT]


@pytest.mark.asyncio
async def test_required_cap_and_rejection_preconditions_hold_under_the_lock(
    live_database: Sessions,
) -> None:
    ledger = await armed(live_database)
    approval, spec = terms()
    with pytest.raises(LiveLedgerError, match="required cap"):
        await ledger.reserve_entry(approval, spec, NOW, required_cap=D("50"))
    order = await ledger.reserve_entry(approval, spec, NOW, required_cap=D("100"))
    with pytest.raises(LiveLedgerError, match="submitting"):
        await ledger.mark_rejected(order.id, NOW)
    assert await ledger.allocation_policy() == LiveAllocationPolicy(cap_quote=D("100"))


def order_fill(
    amount: str, *, fee: str = "0", currency: str = "EUR", settled: bool = True
) -> LiveFill:
    return LiveFill(
        market="BTC-EUR",
        exchange_order_id="order-1",
        fill_id=f"fill-{amount}",
        amount=D(amount),
        price=D("60"),
        taker=True,
        settled=settled,
        fee=D(fee) if settled else None,
        fee_currency=currency if settled else None,
        source=FillSource.REST_ORDER,
        executed_at=NOW,
    )


async def entry_with_fill(
    sessions: Sessions, fill: LiveFill, status: ExchangeStatus
) -> tuple[LiveTradingLedger, LiveOrder]:
    """An entry of ``terms()`` with one REST fill and a confirming terminal snapshot."""
    ledger = await armed(sessions)
    approval, spec = terms()
    entry = await ledger.reserve_entry(approval, spec, NOW)
    await ledger.mark_submitting(entry.id, NOW)
    await snapshot(ledger, entry, ExchangeStatus.NEW)
    await ledger.record_fill(fill, NOW)
    fee = None if fill.fee is None else str(fill.fee)
    await snapshot(ledger, entry, status, str(fill.amount), fee=fee, currency=fill.fee_currency)
    return ledger, entry


def protection_service(ledger: Any, writer: FakeWriter, at: datetime = NOW) -> LiveExecutionService:
    return service(ledger, writer, clock=lambda: at, terms_provider=FakeTerms(market_terms(at=at)))


@pytest.mark.asyncio
async def test_filled_entry_gets_exactly_one_stop_also_at_database_level(
    live_database: Sessions, verified: None
) -> None:
    log: list[str] = []
    ledger, entry = await entry_with_fill(live_database, order_fill("1"), ExchangeStatus.FILLED)
    writer = FakeWriter(log, SubmitResult(outcome=SubmitOutcome.ACCEPTED, exchange_order_id="s"))
    run = protection_service(ledger, writer)

    result = await run.protect_entry(entry.id)

    assert result.outcome == SubmissionOutcome.SUBMITTED
    assert [(stop.amount, stop.trigger_price) for stop in writer.stops] == [(D("1"), D("50"))]
    assert result.order_id is not None
    assert (await stored(live_database, result.order_id)).status == "submitting"
    with pytest.raises(LiveExecutionError, match="single protective stop"):
        await run.protect_entry(entry.id)
    assert len(writer.stops) == 1
    # The partial unique index refuses a second stop even when the ledger is bypassed.
    second = await stored(live_database, result.order_id)
    with pytest.raises(IntegrityError):
        async with live_database() as session, session.begin():
            values = {
                column.name: getattr(second, column.name)
                for column in LiveOrderRecord.__table__.columns
            }
            session.add(
                LiveOrderRecord(
                    **(values | {"id": uuid4(), "client_order_id": uuid4(), "status": "prepared"})
                )
            )


@pytest.mark.asyncio
async def test_partial_fok_entry_can_be_protected_once_without_clearing_incidents(
    live_database: Sessions, verified: None
) -> None:
    log: list[str] = []
    ledger, entry = await entry_with_fill(live_database, order_fill("0.5"), ExchangeStatus.EXPIRED)
    before = await block_reasons(live_database)
    assert {IncidentType.ENTRY_TERMS, IncidentType.PROTECTION} <= set(before)

    result = await protection_service(ledger, FakeWriter(log)).protect_entry(entry.id)

    assert result.outcome == SubmissionOutcome.SUBMITTED
    assert log == ["place_protective_stop"]
    assert await block_reasons(live_database) == before
    async with live_database() as session:
        incidents = list(await session.scalars(select(LiveIncidentRecord)))
    assert incidents and all(incident.resolved_at is None for incident in incidents)


@pytest.mark.asyncio
async def test_unsettled_fill_never_leads_to_a_stop(
    live_database: Sessions, verified: None
) -> None:
    log: list[str] = []
    ledger, entry = await entry_with_fill(
        live_database, order_fill("1", settled=False), ExchangeStatus.FILLED
    )
    result = await protection_service(ledger, FakeWriter(log)).protect_entry(entry.id)
    assert result.outcome == SubmissionOutcome.NOT_READY
    assert log == []


@pytest.mark.asyncio
async def test_base_fee_that_breaks_precision_sends_no_stop(
    live_database: Sessions, verified: None
) -> None:
    log: list[str] = []
    fill = order_fill("1", fee="0.0000000005", currency="BTC")
    ledger, entry = await entry_with_fill(live_database, fill, ExchangeStatus.FILLED)
    result = await protection_service(ledger, FakeWriter(log)).protect_entry(entry.id)
    assert result.outcome == SubmissionOutcome.NOT_PROTECTABLE
    assert "net_amount_not_representable" in result.problems
    assert log == []


@pytest.mark.asyncio
async def test_protection_deadline_is_enforced_by_the_ledger(live_database: Sessions) -> None:
    ledger, entry = await entry_with_fill(live_database, order_fill("1"), ExchangeStatus.FILLED)
    approval, _ = terms()
    stop = LiveOrder(
        id=uuid4(),
        client_order_id=uuid4(),
        market=entry.market,
        role=OrderRole.PROTECTIVE_STOP,
        side="sell",
        order_type="stop_loss",
        amount=D("1"),
        trigger_price=approval.stop_trigger,
        trigger_reference=approval.trigger_reference,
        entry_id=entry.id,
        status=OrderStatus.PREPARED,
        created_at=NOW,
        updated_at=NOW,
    )
    with pytest.raises(LiveLedgerError):
        await ledger.register_protective_stop(stop, approval.protection_deadline)
    await ledger.register_protective_stop(stop, NOW)
    with pytest.raises(LiveLedgerError):
        await ledger.mark_submitting(stop.id, approval.protection_deadline)


@pytest.mark.asyncio
async def test_rejected_stop_keeps_protection_incident_and_blocks_further_stops(
    live_database: Sessions, verified: None
) -> None:
    log: list[str] = []
    ledger, entry = await entry_with_fill(live_database, order_fill("1"), ExchangeStatus.FILLED)
    rejected = SubmitResult(outcome=SubmitOutcome.REJECTED, http_status=400, error_code=205)
    run = protection_service(ledger, FakeWriter(log, rejected))

    result = await run.protect_entry(entry.id)

    assert result.outcome == SubmissionOutcome.REJECTED
    assert result.order_id is not None
    assert (await stored(live_database, result.order_id)).status == "rejected"
    assert IncidentType.PROTECTION in await block_reasons(live_database)
    with pytest.raises(LiveExecutionError, match="single protective stop"):
        await run.protect_entry(entry.id)
    assert log.count("place_protective_stop") == 1


@pytest.mark.asyncio
async def test_migration_refuses_to_bind_existing_approvals() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    schema = f"test_live_{uuid4().hex}"
    admin = create_async_engine(url)
    engine = create_async_engine(
        url, connect_args={"server_settings": {"timezone": "UTC", "search_path": schema}}
    )
    ledger_migration = load_migration("0008_live_ledger.py")
    execution_migration = load_migration("0009_live_execution.py")

    def run(connection: Connection, operation: Callable[[], None]) -> None:
        with Operations.context(MigrationContext.configure(connection)):
            operation()

    try:
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as connection:
            await connection.run_sync(lambda sync: run(sync, ledger_migration.upgrade))
            await connection.execute(
                text(
                    "INSERT INTO live_approvals VALUES ('" + "a" * 64 + "', 'operator', "
                    "'BTC-EUR', 1, 60, 61, 50, 'last_trade', 70, now() + interval '1 minute', "
                    "now())"
                )
            )
        with pytest.raises(RuntimeError, match="not empty"):
            async with engine.begin() as connection:
                await connection.run_sync(lambda sync: run(sync, execution_migration.upgrade))
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()
