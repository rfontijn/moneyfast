"""TASK-025E1: live proposals, operator API and configuration, offline only.

All market observations, clocks and exchange results are synthetic. Nothing here uses a live
account, real credentials or network access. The order submission gate stays closed except
where a test replaces the execution service by a fake.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr, ValidationError
from test_live_ledger import NOW as LEDGER_NOW
from test_live_ledger import terms as ledger_terms
from test_paper_trading_service import PROPOSAL_ID, T0, make_limits, make_market

from app.application import create_app
from app.core.config import Settings
from app.domain.market import ProviderInstrumentMapping
from app.live_trading import limits
from app.live_trading.execution import (
    LiveExecutionConfig,
    LiveExecutionService,
    LiveSubmissionClosedError,
    Submission,
    SubmissionOutcome,
)
from app.live_trading.gateway import (
    APPROVAL_VALIDITY,
    LiveGateway,
    LiveInputsUnavailableError,
    LiveProposalStateError,
)
from app.live_trading.models import (
    ExchangeStatus,
    IncidentType,
    LiveAllocationPolicy,
    LiveMarketTerms,
    LiveOrder,
    LivePortfolio,
    LivePosition,
    LiveTradingState,
    OrderRole,
    OrderStatus,
    PositionOverview,
    PositionStatus,
    ReconciliationIncident,
    TradingStatus,
    TriggerReference,
)
from app.live_trading.proposals import (
    LiveProposal,
    LiveProposalStatus,
    ProposalTerms,
    build_terms,
    proposal_hash,
)
from app.live_trading.service import (
    LiveLedgerError,
    LiveProposalConflictError,
    LiveProposalNotFoundError,
)
from app.paper_trading.gateway import StoredSignalNotFoundError
from app.paper_trading.inputs import AccountFeeSnapshot, SignalKey
from app.risk import RiskEngine
from app.risk.binding import risk_binding_hash
from app.risk.models import PortfolioRiskSnapshot, RiskAssessmentInput, RiskAssessmentStatus

D = Decimal
TOKEN = "synthetic-live-operator-token-" + "y" * 43
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
ROOT = "/api/v1/live"
OPERATOR_ID = 7
MAPPING = ProviderInstrumentMapping(
    instrument_id=make_market().instrument.id, source="bitvavo", external_id="BTC-EUR"
)
KEY = SignalKey.of(make_market().signal)


# Builders.


def live_terms(at: datetime = T0, **changes: Any) -> LiveMarketTerms:
    values: dict[str, Any] = {
        "market": "BTC-EUR",
        "observed_at": at,
        "trading": True,
        "tick_size": D("0.01"),
        "quantity_decimals": 8,
        "min_base": D("0.0001"),
        "min_quote": D("4"),
        "order_types": frozenset({"limit", "stop_loss"}),
    }
    return LiveMarketTerms(**(values | changes))


def portfolio(**changes: Any) -> LivePortfolio:
    values: dict[str, Any] = {
        "cap_quote": D("100"),
        "available_quote": D("100"),
        "daily_loss": D("0"),
        "open_positions": 0,
        "instrument_exposure": D("0"),
    }
    return LivePortfolio(**(values | changes))


def assessed(available: str = "100", daily_loss: str = "0") -> RiskAssessmentInput:
    """The paper test market against the live cap: entry 99, stop 90, quantity 0.091."""
    market = make_market()
    return RiskAssessmentInput(
        signal=market.signal,
        instrument=market.instrument,
        ticker=market.ticker,
        trading_rules=market.trading_rules,
        fee_rates=market.fee_rates,
        portfolio=PortfolioRiskSnapshot(
            quote_asset="EUR",
            equity=D("100"),
            day_start_equity=D("100"),
            available_quote_balance=D(available),
            daily_loss=D(daily_loss),
            open_positions=0,
            instrument_exposure=D("0"),
        ),
        evaluated_at=T0,
    )


EXPECTED = ProposalTerms(
    market="BTC-EUR",
    amount=D("0.091"),
    limit_price=D("99"),
    max_total_cost=D("9.10"),
    stop_trigger=D("90"),
    trigger_reference=TriggerReference.LAST_TRADE,
    take_profit=D("123"),
    max_taker_fee_rate=D("0.01"),
)


# Proposal terms: exact, never rounded in the unsafe direction.


def test_terms_follow_the_assessment_within_the_live_cap() -> None:
    data = assessed()
    assessment = RiskEngine(make_limits()).assess(data)
    assert assessment.quantity == D("0.091")
    assert build_terms(data, assessment, live_terms(), D("100")) == EXPECTED


def test_prices_round_up_to_the_tick_and_amount_down_to_the_decimals() -> None:
    data = assessed()
    assessment = RiskEngine(make_limits()).assess(data)
    terms = build_terms(
        data,
        assessment,
        live_terms(tick_size=D("0.4"), quantity_decimals=2),
        D("100"),
    )
    assert isinstance(terms, ProposalTerms)
    assert (terms.limit_price, terms.stop_trigger, terms.amount) == (
        D("99.2"),
        D("90.0"),
        D("0.09"),
    )
    assert terms.stop_trigger >= data.signal.stop_loss


def test_amount_is_bounded_by_the_remaining_cap_with_a_cent_to_spare() -> None:
    data = assessed()
    assessment = RiskEngine(make_limits()).assess(data)
    terms = build_terms(data, assessment, live_terms(min_quote=D("0.5")), D("5"))
    assert isinstance(terms, ProposalTerms)
    # (5 - 0.01) / (99 * 1.01), floored to eight decimals.
    assert terms.amount == D("0.04990499")
    assert terms.max_total_cost <= D("5")


@pytest.mark.parametrize(
    ("changes", "available", "reason"),
    [
        ({"quantity_decimals": 1}, "100", "amount_rounds_to_zero"),
        ({"market": "ETH-EUR"}, "100", "market_mismatch"),
        ({"trading": False}, "100", "market_not_trading"),
        ({"order_types": frozenset({"limit"})}, "100", "stop_loss_not_supported"),
        ({"min_quote": D("5")}, "100", "stop_below_min_quote_margin"),
        ({}, "0.01", "allocation_insufficient"),
    ],
)
def test_terms_fail_closed(changes: dict[str, Any], available: str, reason: str) -> None:
    data = assessed()
    assessment = RiskEngine(make_limits()).assess(data)
    result = build_terms(data, assessment, live_terms(**changes), D(available))
    assert isinstance(result, tuple)
    assert reason in result


def test_ineligible_assessment_returns_its_reasons() -> None:
    data = assessed(daily_loss="5")
    assessment = RiskEngine(make_limits()).assess(data)
    assert assessment.status is RiskAssessmentStatus.REJECTED
    assert build_terms(data, assessment, live_terms(), D("100")) == assessment.reasons


def test_proposal_hash_binds_identity_signal_terms_and_risk() -> None:
    digest = proposal_hash(PROPOSAL_ID, KEY, EXPECTED, "a" * 64, T0)
    assert digest == proposal_hash(PROPOSAL_ID, KEY, EXPECTED, "a" * 64, T0)
    padded = EXPECTED.model_copy(update={"limit_price": D("99.000000000000000000")})
    assert proposal_hash(PROPOSAL_ID, KEY, padded, "a" * 64, T0) == digest
    changed = EXPECTED.model_copy(update={"amount": D("0.09")})
    assert (
        len(
            {
                digest,
                proposal_hash(uuid4(), KEY, EXPECTED, "a" * 64, T0),
                proposal_hash(PROPOSAL_ID, KEY, changed, "a" * 64, T0),
                proposal_hash(PROPOSAL_ID, KEY, EXPECTED, "b" * 64, T0),
                proposal_hash(PROPOSAL_ID, KEY, EXPECTED, "a" * 64, T0 + timedelta(seconds=1)),
            }
        )
        == 5
    )


def test_proposal_terms_must_bracket_the_limit() -> None:
    with pytest.raises(ValidationError):
        ProposalTerms.model_validate({**EXPECTED.model_dump(), "stop_trigger": D("99")})


# The operator gateway with an in-memory ledger and a fake execution service.


@dataclass
class FakeOperatorLedger:
    stored: dict[UUID, LiveProposal] = field(default_factory=dict)
    figures: LivePortfolio = field(default_factory=portfolio)
    trading: LiveTradingState = field(default_factory=LiveTradingState)
    policy: LiveAllocationPolicy | None = None
    calls: list[tuple[Any, ...]] = field(default_factory=list)
    incident_list: list[ReconciliationIncident] = field(default_factory=list)
    position_list: list[PositionOverview] = field(default_factory=list)

    async def state(self) -> LiveTradingState:
        return self.trading

    async def allocation_policy(self) -> LiveAllocationPolicy | None:
        return self.policy

    async def set_allocation_policy(self, policy: LiveAllocationPolicy) -> None:
        self.calls.append(("set_allocation_policy", policy.cap_quote))
        self.policy = policy

    async def set_state(self, status: TradingStatus) -> LiveTradingState:
        self.calls.append(("set_state", status))
        self.trading = LiveTradingState(status=status)
        return self.trading

    async def portfolio(self, market: str, now: datetime) -> LivePortfolio:
        self.calls.append(("portfolio", market, now))
        return self.figures

    async def create_proposal(self, proposal: LiveProposal) -> tuple[LiveProposal, bool]:
        self.calls.append(("create_proposal", proposal.id))
        self.stored[proposal.id] = proposal
        return proposal, True

    async def proposal(self, proposal_id: UUID) -> LiveProposal | None:
        return self.stored.get(proposal_id)

    async def cancel_proposal(self, proposal_id: UUID, now: datetime) -> LiveProposal:
        proposal = self.stored.get(proposal_id)
        if proposal is None:
            raise LiveProposalNotFoundError("live proposal not found")
        cancelled = proposal.model_copy(
            update={"status": LiveProposalStatus.CANCELLED, "updated_at": now}
        )
        self.stored[proposal_id] = cancelled
        return cancelled

    async def proposals(self, *, pending_only: bool, limit: int) -> list[LiveProposal]:
        self.calls.append(("proposals", pending_only, limit))
        newest = sorted(self.stored.values(), key=lambda item: item.created_at, reverse=True)
        return [
            item for item in newest if not pending_only or item.status is LiveProposalStatus.PENDING
        ][:limit]

    async def positions(self, *, open_only: bool, limit: int) -> list[PositionOverview]:
        self.calls.append(("positions", open_only, limit))
        return self.position_list[:limit]

    async def incidents(self, *, open_only: bool) -> list[ReconciliationIncident]:
        return [i for i in self.incident_list if not open_only or i.resolved_at is None]

    async def resolve_incident(self, incident_id: UUID, reason: str, now: datetime) -> None:
        self.calls.append(("resolve_incident", incident_id, reason, now))

    async def release_unknown(self, order_id: UUID, reason: str, now: datetime) -> None:
        self.calls.append(("release_unknown", order_id, reason, now))


@dataclass
class Notifications:
    count: int = 0

    def append_one(self) -> None:
        self.count += 1


@dataclass
class Harness:
    gateway: LiveGateway
    ledger: Any
    execution: Any
    store: MagicMock
    terms: MagicMock
    notified: Notifications
    now: datetime = T0


def harness(*, closed: bool = False, ledger: Any = None, execution: Any = None) -> Harness:
    """A gateway on synthetic market inputs; ``ledger`` and ``execution`` may be real."""
    market = make_market()
    store, quotes, fees, rules, terms = (MagicMock() for _ in range(5))
    store.get_signal = AsyncMock(return_value=market.signal)
    store.get_instrument = AsyncMock(return_value=market.instrument)
    store.get_mapping = AsyncMock(return_value=MAPPING)
    quotes.get_quote = AsyncMock(return_value=market.ticker)
    fees.get_account_fees = AsyncMock(
        return_value=AccountFeeSnapshot(mapping=MAPPING, rates=market.fee_rates)
    )
    rules.source = "bitvavo"
    rules.get_trading_rules = AsyncMock(return_value=market.trading_rules)
    terms.market_terms = AsyncMock(return_value=live_terms())
    if execution is None:
        execution = MagicMock(spec=LiveExecutionService)
        if closed:
            execution.require_open.side_effect = LiveSubmissionClosedError("closed")
        execution.submit_entry = AsyncMock(
            return_value=Submission(outcome=SubmissionOutcome.SUBMITTED, order_id=uuid4())
        )
    if ledger is None:
        ledger = FakeOperatorLedger()
    notified = Notifications()
    gateway = LiveGateway(
        ledger=ledger,
        execution=execution,
        store=store,
        quotes=quotes,
        fees=fees,
        rules=rules,
        market_terms=terms,
        risk_engine=RiskEngine(make_limits()),
        approved_by="operator",
        operator_id=OPERATOR_ID,
        source="bitvavo",
        markets=("BTC-EUR",),
        timeout_seconds=1,
        clock=lambda: state.now,
        on_submission=notified.append_one,
    )
    state = Harness(
        gateway=gateway,
        ledger=ledger,
        execution=execution,
        store=store,
        terms=terms,
        notified=notified,
    )
    return state


@pytest.mark.asyncio
async def test_create_stores_exact_terms_bound_to_the_assessment() -> None:
    h = harness()
    result = await h.gateway.create(PROPOSAL_ID, KEY)
    proposal = result.proposal
    assert result.created and proposal is not None
    assert proposal.terms == EXPECTED
    assert proposal.status is LiveProposalStatus.PENDING
    assert (proposal.created_at, proposal.expires_at) == (T0, T0 + limits.PROPOSAL_MAX_AGE)
    data = assessed()
    assert proposal.risk_binding_hash == risk_binding_hash(
        data, RiskEngine(make_limits()).assess(data)
    )
    assert proposal.proposal_hash == proposal_hash(
        PROPOSAL_ID, KEY, EXPECTED, proposal.risk_binding_hash, T0
    )
    assert ("portfolio", "BTC-EUR", T0) in h.ledger.calls


@pytest.mark.asyncio
async def test_create_is_idempotent_per_id_and_bound_to_its_signal() -> None:
    h = harness()
    await h.gateway.create(PROPOSAL_ID, KEY)
    again = await h.gateway.create(PROPOSAL_ID, KEY)
    assert not again.created
    assert h.store.get_signal.await_count == 1
    other = KEY.model_copy(update={"strategy_version": "2.0.0"})
    with pytest.raises(LiveProposalConflictError):
        await h.gateway.create(PROPOSAL_ID, other)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("figures", "reason"),
    [
        (portfolio(available_quote=D("0")), "quote_balance_unavailable"),
        (portfolio(available_quote=D("-1")), "quote_balance_unavailable"),
        (portfolio(daily_loss=D("5")), "daily_loss_limit"),
    ],
)
async def test_rejected_creation_stores_nothing(figures: LivePortfolio, reason: str) -> None:
    h = harness()
    h.ledger.figures = figures
    result = await h.gateway.create(PROPOSAL_ID, KEY)
    assert result.proposal is None and reason in result.reasons
    assert not h.ledger.stored


@pytest.mark.asyncio
async def test_unknown_signal_policy_and_market_terms_fail_closed() -> None:
    h = harness()
    h.store.get_signal.return_value = None
    with pytest.raises(StoredSignalNotFoundError):
        await h.gateway.create(PROPOSAL_ID, KEY)

    h = harness()
    h.ledger.figures = portfolio(cap_quote=D("50"))
    with pytest.raises(LiveInputsUnavailableError, match="allocation_policy"):
        await h.gateway.create(PROPOSAL_ID, KEY)

    h = harness()
    h.terms.market_terms.side_effect = RuntimeError("down")
    with pytest.raises(LiveInputsUnavailableError, match="market_terms_unavailable"):
        await h.gateway.create(PROPOSAL_ID, KEY)

    h = harness()
    h.terms.market_terms.return_value = live_terms(at=T0 - timedelta(seconds=61))
    with pytest.raises(LiveInputsUnavailableError, match="market_terms_stale"):
        await h.gateway.create(PROPOSAL_ID, KEY)
    assert not h.ledger.stored


@pytest.mark.asyncio
async def test_approval_is_bound_to_the_proposal_and_a_fresh_assessment() -> None:
    h = harness()
    proposal = (await h.gateway.create(PROPOSAL_ID, KEY)).proposal
    assert proposal is not None
    h.now = T0 + timedelta(seconds=10)
    h.store.get_signal.reset_mock()
    await h.gateway.approve(PROPOSAL_ID)

    h.store.get_signal.assert_awaited_once_with(KEY)
    h.execution.submit_entry.assert_awaited_once()
    approval, spec, data = h.execution.submit_entry.await_args.args
    assert h.execution.submit_entry.await_args.kwargs == {"proposal_id": PROPOSAL_ID}
    assert approval.proposal_hash == proposal.proposal_hash
    assert (approval.approved_by, approval.operator_id) == ("operator", OPERATOR_ID)
    assert (approval.market, approval.amount, approval.max_limit_price) == (
        "BTC-EUR",
        D("0.091"),
        D("99"),
    )
    assert (approval.max_total_cost, approval.stop_trigger, approval.take_profit) == (
        D("9.10"),
        D("90"),
        D("123"),
    )
    assert approval.trigger_reference is TriggerReference.LAST_TRADE
    assert approval.max_protect_base == approval.amount
    assert approval.risk_binding_hash == proposal.risk_binding_hash
    assert approval.risk_evaluated_at == proposal.risk_evaluated_at == T0
    assert approval.approved_at == h.now
    assert approval.expires_at == h.now + APPROVAL_VALIDITY
    assert approval.protection_deadline == h.now + limits.PROTECTION_MAX_WINDOW
    assert (spec.market, spec.amount, spec.limit_price, spec.max_taker_fee_rate) == (
        "BTC-EUR",
        D("0.091"),
        D("99"),
        D("0.01"),
    )
    assert spec.id != spec.client_order_id
    assert data.evaluated_at == h.now and data.portfolio.equity == D("100")


@pytest.mark.asyncio
async def test_markets_outside_the_live_list_are_refused_before_any_exchange_read() -> None:
    h = harness()
    other = make_market(base_asset="ETH").instrument
    h.store.get_instrument.return_value = other
    result = await h.gateway.create(PROPOSAL_ID, KEY)
    assert (result.proposal, result.reasons) == (None, ("market_not_enabled",))
    h.terms.market_terms.assert_not_awaited()
    assert h.ledger.calls == []

    h = harness()
    await h.gateway.create(PROPOSAL_ID, KEY)
    h.gateway._markets = frozenset({"ETH-EUR"})
    with pytest.raises(LiveProposalStateError, match="market_not_enabled"):
        await h.gateway.approve(PROPOSAL_ID)
    h.execution.submit_entry.assert_not_awaited()


@pytest.mark.asyncio
async def test_every_submission_notifies_the_worker_once() -> None:
    h = harness()
    await h.gateway.create(PROPOSAL_ID, KEY)
    assert h.notified.count == 0
    await h.gateway.approve(PROPOSAL_ID)
    assert h.notified.count == 1

    h = harness(closed=True)
    await h.gateway.create(PROPOSAL_ID, KEY)
    with pytest.raises(LiveSubmissionClosedError):
        await h.gateway.approve(PROPOSAL_ID)
    assert h.notified.count == 0


@pytest.mark.asyncio
async def test_closed_gate_refuses_approval_before_any_read() -> None:
    h = harness(closed=True)
    await h.gateway.create(PROPOSAL_ID, KEY)
    h.store.get_signal.reset_mock()
    with pytest.raises(LiveSubmissionClosedError):
        await h.gateway.approve(PROPOSAL_ID)
    h.store.get_signal.assert_not_awaited()
    h.execution.submit_entry.assert_not_awaited()


def test_the_real_execution_service_is_closed_by_default() -> None:
    assert limits.LIVE_ORDER_SUBMISSION_VERIFIED is False
    execution = LiveExecutionService(
        MagicMock(),
        MagicMock(),
        MagicMock(),
        RiskEngine(make_limits()),
        lambda: T0,
        config=LiveExecutionConfig(enabled=True, operator_id=OPERATOR_ID),
    )
    with pytest.raises(LiveSubmissionClosedError):
        execution.require_open()


@pytest.mark.asyncio
async def test_only_a_pending_unexpired_proposal_can_be_approved() -> None:
    h = harness()
    with pytest.raises(LiveProposalNotFoundError):
        await h.gateway.approve(PROPOSAL_ID)
    await h.gateway.create(PROPOSAL_ID, KEY)
    h.now = T0 + limits.PROPOSAL_MAX_AGE
    with pytest.raises(LiveProposalStateError, match="proposal_expired"):
        await h.gateway.approve(PROPOSAL_ID)
    await h.gateway.cancel(PROPOSAL_ID)
    with pytest.raises(LiveProposalStateError, match="proposal_not_pending"):
        await h.gateway.approve(PROPOSAL_ID)
    h.execution.submit_entry.assert_not_awaited()


@pytest.mark.asyncio
async def test_first_arm_stores_the_fixed_cap_and_disable_never_touches_orders() -> None:
    h = harness()
    assert (await h.gateway.arm()).status is TradingStatus.ARMED
    assert h.ledger.calls[:2] == [
        ("set_allocation_policy", limits.LIVE_CAP_EUR),
        ("set_state", TradingStatus.ARMED),
    ]
    assert (await h.gateway.disable()).status is TradingStatus.DISABLED
    h.execution.submit_entry.assert_not_awaited()
    h.execution.protect_entry.assert_not_called()

    h = harness()
    h.ledger.policy = LiveAllocationPolicy(cap_quote=D("50"))
    with pytest.raises(LiveLedgerError):
        await h.gateway.arm()
    assert ("set_state", TradingStatus.ARMED) not in h.ledger.calls


# The HTTP boundary.


def live_settings(settings: Settings, **changes: Any) -> Settings:
    return Settings.model_validate(
        settings.model_dump()
        | {
            "live_trading_api_enabled": True,
            "live_trading_operator_token": SecretStr(TOKEN),
            "live_trading_operator_name": "operator",
            "live_trading_operator_id": OPERATOR_ID,
            "live_trading_risk_limits": make_limits(),
            "live_trading_timeout_seconds": 1,
            "live_trading_markets": ("BTC-EUR",),
            "live_bitvavo_api_key": SecretStr("c" * 64),
            "live_bitvavo_api_secret": SecretStr("d" * 64),
        }
        | changes
    )


@pytest.fixture
def live_harness() -> Harness:
    return harness()


@pytest.fixture
def live_app(settings: Settings, live_harness: Harness) -> FastAPI:
    app = create_app(live_settings(settings))
    app.state.live_gateway = live_harness.gateway
    return app


@pytest_asyncio.fixture
async def client(live_app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=live_app, raise_app_exceptions=False),
        base_url="http://testserver",
        headers=HEADERS,
    ) as http:
        yield http


def create_body() -> dict[str, object]:
    return {"proposal_id": str(PROPOSAL_ID), "signal_key": KEY.model_dump(mode="json")}


@pytest.mark.asyncio
async def test_default_off_has_no_live_routes_or_providers(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = MagicMock()
    database = MagicMock()
    database.dispose = AsyncMock()
    monkeypatch.setattr("app.application.Database", MagicMock(return_value=database))
    monkeypatch.setattr("app.application.configure_logging", MagicMock())
    monkeypatch.setattr("app.live_trading.runtime.create_live_runtime", factory)
    assert settings.live_trading_api_enabled is False
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        assert not hasattr(app.state, "live_gateway")
        factory.assert_not_called()
    assert not any(path.startswith(ROOT) for path in app.openapi()["paths"])
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", headers=HEADERS
    ) as http:
        assert (await http.post(f"{ROOT}/arm")).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("authorization", ["", "Basic wrong", "Bearer wrong"])
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/proposals"),
        ("post", f"/proposals/{PROPOSAL_ID}/approve"),
        ("post", "/arm"),
        ("post", "/disable"),
        ("get", "/incidents"),
        ("get", "/proposals"),
        ("get", "/positions"),
        ("get", "/does-not-exist"),
    ],
)
async def test_every_live_path_requires_the_live_token(
    client: AsyncClient, live_harness: Harness, authorization: str, method: str, path: str
) -> None:
    headers = {"Authorization": authorization} if authorization else {}
    client.headers.pop("Authorization")
    response = await client.request(method, f"{ROOT}{path}", headers=headers, json={})
    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["www-authenticate"] == "Bearer"
    assert live_harness.ledger.calls == []
    live_harness.execution.submit_entry.assert_not_awaited()


@pytest.mark.asyncio
async def test_paper_token_does_not_open_the_live_api(settings: Settings) -> None:
    paper_token = "synthetic-operator-token-" + "x" * 43
    app = create_app(
        live_settings(settings).model_copy(
            update={"paper_trading_operator_token": SecretStr(paper_token)}
        )
    )
    app.state.live_gateway = harness().gateway
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {paper_token}"},
    ) as http:
        assert (await http.get(f"{ROOT}/state")).status_code == 401


@pytest.mark.asyncio
async def test_create_and_read_a_proposal(client: AsyncClient, live_harness: Harness) -> None:
    created = await client.post(f"{ROOT}/proposals", json=create_body())
    assert created.status_code == 201, created.text
    assert created.headers["cache-control"] == "no-store"
    body = created.json()
    assert body["status"] == "pending"
    assert (body["market"], D(body["amount"]), D(body["limit_price"])) == (
        "BTC-EUR",
        D("0.091"),
        D("99"),
    )
    assert body["trigger_reference"] == "last_trade"
    assert (await client.post(f"{ROOT}/proposals", json=create_body())).status_code == 200
    read = await client.get(f"{ROOT}/proposals/{PROPOSAL_ID}")
    assert read.status_code == 200 and read.json() == body
    live_harness.now = T0 + limits.PROPOSAL_MAX_AGE
    assert (await client.get(f"{ROOT}/proposals/{PROPOSAL_ID}")).json()["status"] == "expired"
    assert (await client.get(f"{ROOT}/proposals/{uuid4()}")).status_code == 404


@pytest.mark.asyncio
async def test_create_rejects_extra_fields_and_reports_rejections(
    client: AsyncClient, live_harness: Harness
) -> None:
    extra = await client.post(f"{ROOT}/proposals", json=create_body() | {"amount": "1"})
    assert extra.status_code == 422
    assert extra.headers["cache-control"] == "no-store"
    live_harness.ledger.figures = portfolio(daily_loss=D("5"))
    rejected = await client.post(f"{ROOT}/proposals", json=create_body())
    assert rejected.status_code == 422
    assert rejected.json()["detail"] == {
        "code": "creation_rejected",
        "reasons": ["daily_loss_limit"],
    }


@pytest.mark.asyncio
async def test_approve_submits_once_and_reports_the_outcome(
    client: AsyncClient, live_harness: Harness
) -> None:
    await client.post(f"{ROOT}/proposals", json=create_body())
    with_body = await client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve", json={"a": 1})
    assert with_body.status_code == 422
    live_harness.execution.submit_entry.assert_not_awaited()
    approved = await client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve")
    assert approved.status_code == 200, approved.text
    assert approved.json()["submission"]["outcome"] == "submitted"
    live_harness.execution.submit_entry.assert_awaited_once()


@pytest.mark.asyncio
async def test_approve_reports_closed_gate_refusals_and_unavailable_inputs(
    client: AsyncClient, live_harness: Harness
) -> None:
    await client.post(f"{ROOT}/proposals", json=create_body())
    live_harness.execution.require_open.side_effect = LiveSubmissionClosedError("closed")
    closed = await client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve")
    assert closed.status_code == 409
    assert closed.json()["detail"] == {"code": "live_submission_closed"}
    live_harness.execution.require_open.side_effect = None

    live_harness.execution.submit_entry.side_effect = LiveLedgerError("entry is not permitted")
    refused = await client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve")
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "live_refused"

    live_harness.terms.market_terms.side_effect = RuntimeError("down")
    unavailable = await client.post(
        f"{ROOT}/proposals", json=create_body() | {"proposal_id": str(uuid4())}
    )
    assert unavailable.status_code == 503
    assert unavailable.json()["detail"] == {"code": "market_inputs_unavailable"}


@pytest.mark.asyncio
async def test_state_arm_and_emergency_stop(client: AsyncClient, live_harness: Harness) -> None:
    state = await client.get(f"{ROOT}/state")
    assert state.json() == {
        "status": "disabled",
        "block_reasons": [],
        "cap_quote": None,
        "submission_open": True,
    }
    armed = await client.post(f"{ROOT}/arm")
    assert armed.status_code == 200 and armed.json()["status"] == "armed"
    assert D(armed.json()["cap_quote"]) == D("100")
    stopped = await client.post(f"{ROOT}/disable")
    assert stopped.status_code == 200 and stopped.json()["status"] == "disabled"
    live_harness.execution.submit_entry.assert_not_awaited()
    live_harness.execution.require_open.side_effect = LiveSubmissionClosedError("closed")
    assert (await client.get(f"{ROOT}/state")).json()["submission_open"] is False


@pytest.mark.asyncio
async def test_proposal_overview_lists_newest_first_with_derived_expiry(
    client: AsyncClient, live_harness: Harness
) -> None:
    assert (await client.post(f"{ROOT}/proposals", json=create_body())).status_code == 201
    stored = live_harness.ledger.stored[PROPOSAL_ID]
    older = stored.model_copy(
        update={
            "id": uuid4(),
            "status": LiveProposalStatus.CANCELLED,
            "created_at": T0 - timedelta(minutes=5),
        }
    )
    live_harness.ledger.stored[older.id] = older
    pending = await client.get(f"{ROOT}/proposals")
    assert pending.status_code == 200
    assert pending.headers["cache-control"] == "no-store"
    assert [item["proposal_id"] for item in pending.json()] == [str(PROPOSAL_ID)]
    everything = await client.get(f"{ROOT}/proposals", params={"pending_only": "false"})
    assert [item["proposal_id"] for item in everything.json()] == [
        str(PROPOSAL_ID),
        str(older.id),
    ]
    assert ("proposals", True, 100) in live_harness.ledger.calls
    live_harness.now = T0 + limits.PROPOSAL_MAX_AGE
    assert (await client.get(f"{ROOT}/proposals")).json()[0]["status"] == "expired"
    live_harness.execution.submit_entry.assert_not_awaited()


def overview(
    *,
    stop_status: OrderStatus | None = None,
    net_base: str = "1",
    status: PositionStatus = PositionStatus.OPEN,
    with_approval: bool = True,
) -> PositionOverview:
    approval, spec = ledger_terms()
    entry = LiveOrder(
        id=spec.id,
        client_order_id=spec.client_order_id,
        market=spec.market,
        role=OrderRole.ENTRY,
        side="buy",
        order_type="limit",
        time_in_force="FOK",
        amount=spec.amount,
        limit_price=spec.limit_price,
        approval_hash=approval.proposal_hash,
        status=OrderStatus.FILLED,
        exchange_status=ExchangeStatus.FILLED,
        created_at=LEDGER_NOW,
        updated_at=LEDGER_NOW,
    )
    stop = None
    if stop_status is not None:
        stop = LiveOrder(
            id=uuid4(),
            client_order_id=uuid4(),
            market=spec.market,
            role=OrderRole.PROTECTIVE_STOP,
            side="sell",
            order_type="stop_loss",
            amount=D(net_base),
            trigger_price=approval.stop_trigger,
            trigger_reference=approval.trigger_reference,
            entry_id=entry.id,
            status=stop_status,
            exchange_status=ExchangeStatus.AWAITING_TRIGGER,
            created_at=LEDGER_NOW,
            updated_at=LEDGER_NOW,
        )
    return PositionOverview(
        entry=entry,
        position=LivePosition(
            entry_id=entry.id,
            net_base=D(net_base),
            cost_quote=D("60"),
            protected_base=D(net_base) if stop_status is OrderStatus.OPEN else D("0"),
            status=status,
        ),
        approval=approval if with_approval else None,
        stop=stop,
    )


@pytest.mark.asyncio
async def test_position_overview_shows_the_stop_and_an_overdue_protection(
    client: AsyncClient, live_harness: Harness
) -> None:
    protected = overview(stop_status=OrderStatus.OPEN)
    unprotected = overview()
    closed = overview(net_base="0", status=PositionStatus.CLOSED)
    orphan = overview(with_approval=False)
    live_harness.ledger.position_list = [protected, unprotected, closed, orphan]
    deadline = unprotected.approval.protection_deadline if unprotected.approval else None
    assert deadline is not None

    live_harness.now = deadline - timedelta(seconds=1)
    early = (await client.get(f"{ROOT}/positions")).json()
    assert [item["protection_overdue"] for item in early] == [False, False, False, True]
    first = early[0]
    assert (first["entry_id"], first["market"], first["status"]) == (
        str(protected.entry.id),
        "BTC-EUR",
        "open",
    )
    assert (D(first["net_base"]), D(first["cost_quote"]), D(first["protected_base"])) == (
        D("1"),
        D("60"),
        D("1"),
    )
    assert first["entry_status"] == "filled" and first["entry_exchange_status"] == "filled"
    assert (D(first["stop_trigger"]), D(first["take_profit"])) == (D("50"), D("70"))
    assert first["stop"]["order_id"] == str(protected.stop.id if protected.stop else None)
    assert (first["stop"]["status"], first["stop"]["exchange_status"]) == (
        "open",
        "awaiting_trigger",
    )
    assert early[1]["stop"] is None
    assert early[3]["protection_deadline"] is None and early[3]["approved_at"] is None

    live_harness.now = deadline
    late = await client.get(f"{ROOT}/positions", params={"open_only": "false"})
    assert late.headers["cache-control"] == "no-store"
    assert [item["protection_overdue"] for item in late.json()] == [False, True, False, True]
    assert ("positions", True, 100) in live_harness.ledger.calls
    assert ("positions", False, 100) in live_harness.ledger.calls
    live_harness.execution.submit_entry.assert_not_awaited()


@pytest.mark.asyncio
async def test_incidents_resolution_and_manual_release_require_a_reason(
    client: AsyncClient, live_harness: Harness
) -> None:
    incident = ReconciliationIncident(
        id=uuid4(),
        kind=IncidentType.UNKNOWN_SUBMIT,
        order_id=uuid4(),
        description="Order submission outcome is unknown.",
        opened_at=T0,
    )
    live_harness.ledger.incident_list = [incident]
    listed = await client.get(f"{ROOT}/incidents")
    assert [item["id"] for item in listed.json()] == [str(incident.id)]
    assert listed.json()[0]["kind"] == "unknown_submit"

    for path in (
        f"/incidents/{incident.id}/resolve",
        f"/orders/{incident.order_id}/release-unknown",
    ):
        for body in ({}, {"reason": "  "}, {"reason": "x" * 257}, {"reason": "ok", "extra": 1}):
            assert (await client.post(f"{ROOT}{path}", json=body)).status_code == 422
        assert (
            await client.post(f"{ROOT}{path}", json={"reason": "Checked Bitvavo history"})
        ).status_code == 204
    assert [call[0] for call in live_harness.ledger.calls] == [
        "resolve_incident",
        "release_unknown",
    ]
    assert all(call[2] == "Checked Bitvavo history" for call in live_harness.ledger.calls)


@pytest.mark.asyncio
async def test_unexpected_failures_are_not_disclosed(
    client: AsyncClient, live_harness: Harness
) -> None:
    live_harness.store.get_signal.side_effect = RuntimeError("secret detail")
    response = await client.post(f"{ROOT}/proposals", json=create_body())
    assert response.status_code == 500
    assert response.text == "Internal Server Error"
    assert response.headers["cache-control"] == "no-store"


# Configuration.


@pytest.mark.parametrize(
    "field_name",
    [
        "live_trading_operator_token",
        "live_trading_operator_name",
        "live_trading_operator_id",
        "live_trading_risk_limits",
        "live_trading_timeout_seconds",
        "live_bitvavo_api_key",
        "live_bitvavo_api_secret",
        "live_trading_markets",
    ],
)
def test_enabled_live_api_requires_complete_config(settings: Settings, field_name: str) -> None:
    empty: object = () if field_name == "live_trading_markets" else None
    values = live_settings(settings).model_dump() | {field_name: empty}
    with pytest.raises(ValidationError):
        Settings.model_validate(values)


@pytest.mark.parametrize(
    "changes",
    [
        {"live_bitvavo_api_secret": SecretStr("c" * 64)},
        {"live_trading_operator_token": SecretStr("c" * 64)},
        {"paper_bitvavo_api_key": SecretStr("c" * 64)},
        {"admin_api_token": SecretStr(TOKEN)},
        {"realtime_events_token": SecretStr("d" * 64)},
        {"live_trading_operator_id": 0},
        {"live_trading_operator_id": 2**63},
        {"live_trading_operator_name": "bad name"},
        {"live_trading_markets": ("BTC-USDC",)},
        {"live_trading_markets": tuple(f"C{i}-EUR" for i in range(11))},
    ],
)
def test_live_credentials_are_distinct_and_valid(
    settings: Settings, changes: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError) as error:
        Settings.model_validate(live_settings(settings).model_dump() | changes)
    assert "c" * 64 not in str(error.value)


def test_live_api_is_off_by_default_and_limits_parse_from_json(settings: Settings) -> None:
    assert settings.live_trading_api_enabled is False
    values = live_settings(settings).model_dump() | {
        "live_trading_risk_limits": make_limits().model_dump_json()
    }
    assert Settings.model_validate(values).live_trading_risk_limits == make_limits()
