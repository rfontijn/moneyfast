"""Persistent paper administration.

The ledger tests are offline. The service tests need TEST_DATABASE_URL
(postgresql+asyncpg://...) and are skipped without it.
"""

import asyncio
import contextlib
import importlib.util
import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pydantic import ValidationError
from sqlalchemy import text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.domain.market import (
    FeeRateOrigin,
    FeeRates,
    Instrument,
    InstrumentId,
    MarketStatus,
    MarketType,
    Ticker,
    TimeFrame,
    TradingRules,
)
from app.infrastructure.database import Base
from app.infrastructure.persistence import (
    InstrumentRepository,
    PaperAccountRecord,
    PaperPositionRecord,
    PaperRepository,
)
from app.paper_trading import (
    PaperAccount,
    PaperAccountSummary,
    PaperClosePolicy,
    PaperCloseRequest,
    PaperLedgerError,
    PaperPosition,
    PaperPositionStatus,
    PaperProposal,
    PaperProposalStatus,
    PaperTradingPolicy,
    approve_proposal,
    create_proposal,
    day_start,
    portfolio_snapshot,
    position_from_proposal,
)
from app.paper_trading.calculations import stop_value
from app.paper_trading.service import (
    PaperAccountNotFoundError,
    PaperCloseResult,
    PaperConflictError,
    PaperCreationResult,
    PaperMarketSnapshot,
    PaperPositionNotFoundError,
    PaperProposalNotFoundError,
    PaperTradingService,
    _is_close_id_violation,
)
from app.risk import PortfolioRiskSnapshot, RiskAssessmentInput, RiskLimits
from app.signals.models import SUPPORTING_INDICATORS, ScoreComponents, Signal, SignalConfig
from app.strategies import EmaTrendRsiConfig, StrategyDirection

D = Decimal
T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
T1 = T0 + timedelta(seconds=1)
OPENED = T0 - timedelta(hours=1)
MIDNIGHT = datetime(2026, 1, 6, tzinfo=UTC)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
ETH = InstrumentId(UUID("00000000-0000-4000-8000-000000000004"))
PROPOSAL_ID = UUID("00000000-0000-4000-8000-000000000002")
OTHER_ID = UUID("00000000-0000-4000-8000-000000000003")
CROSS_QUOTE_PROPOSAL_ID = UUID("00000000-0000-4000-8000-000000000005")
DEFAULT_CLOSE_ID = UUID("00000000-0000-4000-8000-000000000006")
INITIAL_CASH = D("10000")
# Default fill: 9.182 at 99 with a 1% taker fee, valued at a stop fill of 90.
TOTAL_COST = D("918.10818")
STOP_VALUE = D("818.1162")


def make_limits() -> RiskLimits:
    return RiskLimits(
        max_risk_per_trade_fraction=D("0.01"),
        max_daily_loss_fraction=D("0.05"),
        max_instrument_exposure_fraction=D("0.5"),
        min_reward_risk_ratio=D("2"),
        max_spread_fraction=D("0.02"),
        max_slippage_fraction=D("0"),
        max_entry_deviation_fraction=D("0.02"),
        max_open_positions=5,
        max_quote_age_seconds=60,
        max_rules_age_seconds=60,
        max_fee_age_seconds=60,
    )


def make_policy(max_signal_age_seconds: int = 120) -> PaperTradingPolicy:
    return PaperTradingPolicy(
        max_signal_age_seconds=max_signal_age_seconds, max_proposal_age_seconds=60
    )


def make_instrument() -> Instrument:
    return Instrument(
        id=BTC,
        symbol="BTC-EUR",
        base_asset="BTC",
        quote_asset="EUR",
        market_type=MarketType.CRYPTO_SPOT,
    )


def make_market(
    time: datetime = T0,
    *,
    origin: FeeRateOrigin = FeeRateOrigin.ACCOUNT,
    instrument_id: InstrumentId = BTC,
    base_asset: str = "BTC",
    quote_asset: str = "EUR",
) -> PaperMarketSnapshot:
    """The signal is fixed at T0; quotes, rules and fees are observed at ``time``."""
    return PaperMarketSnapshot(
        signal=Signal(
            instrument_id=instrument_id,
            source="bitvavo",
            timeframe=TimeFrame.M1,
            candle_open_time=T0 - timedelta(minutes=1),
            candle_close_time=T0,
            signal_time=T0,
            direction=StrategyDirection.LONG,
            strategy_id="ema_trend_rsi",
            strategy_version="1.0.0",
            strategy_config=EmaTrendRsiConfig(rsi_max=D("65.5")),
            reference_entry_price=D("99"),
            stop_loss=D("90"),
            take_profit=D("123"),
            risk_per_unit=D("9"),
            technical_score=D("80"),
            score_components=ScoreComponents(trend=D("1"), volume=D("1"), rsi=D("0.4")),
            supporting_indicators=tuple((name, D("1")) for name in SUPPORTING_INDICATORS),
            signal_config=SignalConfig(),
            explanation="Synthetic LONG reference levels, not execution prices.",
        ),
        instrument=Instrument(
            id=instrument_id,
            symbol=f"{base_asset}-{quote_asset}",
            base_asset=base_asset,
            quote_asset=quote_asset,
            market_type=MarketType.CRYPTO_SPOT,
        ),
        ticker=Ticker(
            instrument_id=instrument_id,
            source="bitvavo",
            timestamp=time,
            last_price=D("99"),
            best_bid=D("99"),
            best_ask=D("99"),
            volume_24h=D("1"),
        ),
        trading_rules=TradingRules(
            instrument_id=instrument_id,
            source="bitvavo",
            observed_at=time,
            market_status=MarketStatus.OPEN,
            price_step=D("0.05"),
            quantity_step=D("0.001"),
            minimum_base_quantity=D("0.001"),
            minimum_quote_notional=D("5"),
        ),
        fee_rates=FeeRates(
            source="bitvavo",
            observed_at=time,
            origin=origin,
            maker_fee_rate=None,
            taker_fee_rate=D("0.01"),
        ),
        evaluated_at=time,
    )


def fresh_portfolio() -> PortfolioRiskSnapshot:
    return PortfolioRiskSnapshot(
        quote_asset="EUR",
        equity=INITIAL_CASH,
        day_start_equity=INITIAL_CASH,
        available_quote_balance=INITIAL_CASH,
        daily_loss=D("0"),
        open_positions=0,
        instrument_exposure=D("0"),
    )


def risk_input(market: PaperMarketSnapshot) -> RiskAssessmentInput:
    return RiskAssessmentInput(
        signal=market.signal,
        instrument=market.instrument,
        ticker=market.ticker,
        trading_rules=market.trading_rules,
        fee_rates=market.fee_rates,
        portfolio=fresh_portfolio(),
        evaluated_at=market.evaluated_at,
    )


def filled_proposal() -> PaperProposal:
    created = create_proposal(PROPOSAL_ID, risk_input(make_market()), make_limits(), make_policy())
    assert created.proposal is not None, created.reasons
    return approve_proposal(created.proposal, PROPOSAL_ID, risk_input(make_market(T1)))


def make_position(
    filled_at: datetime = T0,
    *,
    proposal_id: UUID = PROPOSAL_ID,
    instrument_id: InstrumentId = BTC,
    quote_asset: str = "EUR",
) -> PaperPosition:
    return PaperPosition(
        proposal_id=proposal_id,
        instrument_id=instrument_id,
        source="bitvavo",
        quote_asset=quote_asset,
        filled_at=filled_at,
        quantity=D("9.182"),
        entry_price=D("99"),
        fee_rate=D("0.01"),
        notional=D("909.018"),
        fee=D("9.09018"),
        total_cost=TOTAL_COST,
        stop_fill=D("90"),
        stop_value=STOP_VALUE,
    )


def make_account(
    cash: Decimal = INITIAL_CASH,
    opened_at: datetime = OPENED,
    last_activity_at: datetime | None = None,
) -> PaperAccount:
    return PaperAccount(
        quote_asset="EUR",
        initial_cash=INITIAL_CASH,
        cash=cash,
        opened_at=opened_at,
        last_activity_at=opened_at if last_activity_at is None else last_activity_at,
    )


def make_close_request(
    *,
    close_id: UUID = DEFAULT_CLOSE_ID,
    evaluated_at: datetime = T1 + timedelta(seconds=1),
    price_observed_at: datetime | None = None,
    reference_price: Decimal = D("100.05"),
    instrument_id: InstrumentId = BTC,
    base_asset: str = "BTC",
    quote_asset: str = "EUR",
    market_status: MarketStatus = MarketStatus.OPEN,
    fee_origin: FeeRateOrigin = FeeRateOrigin.ACCOUNT,
    taker_fee_rate: Decimal | None = D("0.01"),
    slippage_fraction: Decimal = D("0"),
) -> PaperCloseRequest:
    observed_at = evaluated_at if price_observed_at is None else price_observed_at
    return PaperCloseRequest(
        close_id=close_id,
        evaluated_at=evaluated_at,
        reference_price=reference_price,
        price_observed_at=observed_at,
        instrument=Instrument(
            id=instrument_id,
            symbol=f"{base_asset}-{quote_asset}",
            base_asset=base_asset,
            quote_asset=quote_asset,
            market_type=MarketType.CRYPTO_SPOT,
        ),
        trading_rules=TradingRules(
            instrument_id=instrument_id,
            source="bitvavo",
            observed_at=evaluated_at,
            market_status=market_status,
            price_step=D("0.05"),
            quantity_step=D("0.001"),
            minimum_base_quantity=D("0.001"),
            minimum_quote_notional=D("5"),
        ),
        fee_rates=FeeRates(
            source="bitvavo",
            observed_at=evaluated_at,
            origin=fee_origin,
            maker_fee_rate=None,
            taker_fee_rate=taker_fee_rate,
        ),
        policy=PaperClosePolicy(
            max_price_age_seconds=60,
            max_rules_age_seconds=60,
            max_fee_age_seconds=60,
            slippage_fraction=slippage_fraction,
        ),
    )


# Offline ledger valuation.


def test_stop_value_is_exact_net_stop_proceeds() -> None:
    assert stop_value(D("9.182"), D("90"), D("0.01")) == STOP_VALUE


def test_position_amounts_are_validated_exactly() -> None:
    position = make_position()
    values = {name: getattr(position, name) for name in PaperPosition.model_fields}
    with pytest.raises(ValidationError):
        PaperPosition.model_validate(values | {"stop_value": STOP_VALUE + D("0.0000001")})
    with pytest.raises(ValidationError):
        PaperPosition.model_validate(values | {"total_cost": TOTAL_COST - D("0.00001")})
    with pytest.raises(ValidationError):
        PaperPosition.model_validate(values | {"quantity": 9.182})


def test_position_from_a_filled_proposal_is_valued_at_its_stop_fill() -> None:
    filled = filled_proposal()
    assert filled.status is PaperProposalStatus.FILLED
    assert position_from_proposal(filled) == make_position(T1)


def test_only_a_filled_proposal_has_a_position() -> None:
    created = create_proposal(PROPOSAL_ID, risk_input(make_market()), make_limits(), make_policy())
    assert created.proposal is not None
    with pytest.raises(ValueError, match="only a filled proposal"):
        position_from_proposal(created.proposal)


def test_portfolio_values_open_positions_at_their_stop_including_fee() -> None:
    other = make_position(proposal_id=OTHER_ID, instrument_id=ETH)
    account = make_account(INITIAL_CASH - 2 * TOTAL_COST)
    snapshot = portfolio_snapshot(account, [make_position(), other], BTC, T1)
    assert snapshot == PortfolioRiskSnapshot(
        quote_asset="EUR",
        equity=D("9800.01604"),
        day_start_equity=INITIAL_CASH,
        available_quote_balance=D("8163.78364"),
        daily_loss=D("199.98396"),
        open_positions=2,
        instrument_exposure=TOTAL_COST,
    )
    eth = portfolio_snapshot(account, [make_position(), other], ETH, T1)
    assert eth.instrument_exposure == TOTAL_COST


def test_empty_account_has_full_equity_and_no_loss() -> None:
    assert portfolio_snapshot(make_account(), [], BTC, T0) == fresh_portfolio()


def test_daily_loss_is_measured_from_midnight_utc() -> None:
    account = make_account(INITIAL_CASH - TOTAL_COST, T0 - timedelta(days=1))
    equity = INITIAL_CASH - TOTAL_COST + STOP_VALUE

    next_day = portfolio_snapshot(account, [make_position()], BTC, MIDNIGHT)
    assert next_day.equity == equity
    assert next_day.day_start_equity == equity
    assert next_day.daily_loss == 0

    same_day = portfolio_snapshot(account, [make_position()], BTC, MIDNIGHT - timedelta(minutes=1))
    assert same_day.day_start_equity == INITIAL_CASH
    assert same_day.daily_loss == D("99.99198")

    at_midnight = portfolio_snapshot(account, [make_position(MIDNIGHT)], BTC, MIDNIGHT)
    assert at_midnight.day_start_equity == INITIAL_CASH
    assert at_midnight.daily_loss == D("99.99198")


def test_day_start_is_midnight_utc_of_the_evaluation_time() -> None:
    local = datetime(2026, 1, 6, 0, 30, tzinfo=timezone(timedelta(hours=2)))
    assert day_start(local) == datetime(2026, 1, 5, tzinfo=UTC)
    assert day_start(MIDNIGHT) == MIDNIGHT


def test_inconsistent_cash_is_a_ledger_error() -> None:
    with pytest.raises(PaperLedgerError, match="cash"):
        portfolio_snapshot(make_account(), [make_position()], BTC, T1)


def test_foreign_position_is_a_ledger_error() -> None:
    account = make_account(INITIAL_CASH - TOTAL_COST)
    with pytest.raises(PaperLedgerError, match="belong"):
        portfolio_snapshot(account, [make_position(quote_asset="USDC")], BTC, T1)


def test_evaluation_before_recorded_activity_is_refused() -> None:
    with pytest.raises(ValueError, match="precede"):
        portfolio_snapshot(make_account(), [], BTC, OPENED - timedelta(microseconds=1))
    account = make_account(INITIAL_CASH - TOTAL_COST)
    with pytest.raises(ValueError, match="precede"):
        portfolio_snapshot(account, [make_position(T1)], BTC, T0)


def test_non_positive_equity_is_a_ledger_error() -> None:
    # With a 100% fee the net stop proceeds are zero, so the account has no equity left.
    worthless = PaperPosition(
        proposal_id=PROPOSAL_ID,
        instrument_id=BTC,
        source="bitvavo",
        quote_asset="EUR",
        filled_at=T0,
        quantity=D("1"),
        entry_price=D("1"),
        fee_rate=D("1"),
        notional=D("1"),
        fee=D("1"),
        total_cost=D("2"),
        stop_fill=D("1"),
        stop_value=D("0"),
    )
    account = PaperAccount(
        quote_asset="EUR",
        initial_cash=D("2"),
        cash=D("0"),
        opened_at=OPENED,
        last_activity_at=OPENED,
    )
    with pytest.raises(PaperLedgerError, match="equity"):
        portfolio_snapshot(account, [worthless], BTC, T1)


def test_creation_result_is_either_a_proposal_or_reasons() -> None:
    with pytest.raises(ValidationError):
        PaperCreationResult(proposal=None, reasons=(), created=False)
    with pytest.raises(ValidationError):
        PaperCreationResult(proposal=filled_proposal(), reasons=(), created=True)


class _DriverUniqueViolation(Exception):
    constraint_name = "uq_paper_positions_close_id"


class _AdaptedDriverError(Exception):
    """Mimics the SQLAlchemy asyncpg adapter, which keeps the driver error on ``orig``."""

    def __init__(self, orig: BaseException) -> None:
        super().__init__("adapted driver error")
        self.orig = orig


def test_close_id_violation_is_found_on_the_wrapped_asyncpg_error() -> None:
    nested = IntegrityError("UPDATE", None, _AdaptedDriverError(_DriverUniqueViolation()))
    assert _is_close_id_violation(nested)
    chained = _AdaptedDriverError(ValueError("adapter"))
    chained.__cause__ = _DriverUniqueViolation()
    assert _is_close_id_violation(IntegrityError("UPDATE", None, chained))
    other = IntegrityError("UPDATE", None, _AdaptedDriverError(ValueError("other")))
    assert not _is_close_id_violation(other)


# PostgreSQL service tests.


@pytest_asyncio.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    schema = f"test_{uuid4().hex}"
    admin = create_async_engine(url)
    engine = create_async_engine(
        url, connect_args={"server_settings": {"timezone": "UTC", "search_path": schema}}
    )
    try:
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session, session.begin():
            await InstrumentRepository(session).add(make_instrument())
        yield factory
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


@pytest_asyncio.fixture
async def service(sessions: async_sessionmaker[AsyncSession]) -> PaperTradingService:
    paper = PaperTradingService(sessions)
    await paper.open_account("EUR", INITIAL_CASH, OPENED)
    return paper


async def create_pending(
    service: PaperTradingService, proposal_id: UUID = PROPOSAL_ID
) -> PaperProposal:
    result = await service.create_proposal(proposal_id, make_market(), make_limits(), make_policy())
    assert result.proposal is not None, result.reasons
    return result.proposal


@pytest.mark.asyncio
async def test_account_amounts_round_trip_without_rounding(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    paper = PaperTradingService(sessions)
    amount = D("10000.1234567890123456789012345")
    opened = await paper.open_account("USDC", amount, OPENED)
    assert opened.cash == amount
    stored = await paper.get_account("USDC")
    assert stored == opened
    assert stored is not None and str(stored.initial_cash) == str(amount)


@pytest.mark.asyncio
async def test_opening_an_account_is_idempotent(service: PaperTradingService) -> None:
    again = await service.open_account("EUR", INITIAL_CASH, OPENED)
    assert again == make_account()
    with pytest.raises(PaperConflictError):
        await service.open_account("EUR", D("5000"), OPENED)
    with pytest.raises(PaperConflictError):
        await service.open_account("EUR", INITIAL_CASH, T0)
    assert await service.get_account("USD") is None


@pytest.mark.asyncio
async def test_creation_requires_an_account(sessions: async_sessionmaker[AsyncSession]) -> None:
    with pytest.raises(PaperAccountNotFoundError):
        await PaperTradingService(sessions).create_proposal(
            PROPOSAL_ID, make_market(), make_limits(), make_policy()
        )


@pytest.mark.asyncio
async def test_creation_stores_a_pending_proposal_assessed_against_the_account(
    service: PaperTradingService,
) -> None:
    result = await service.create_proposal(PROPOSAL_ID, make_market(), make_limits(), make_policy())
    assert result.created
    assert result.reasons == ()
    proposal = result.proposal
    assert proposal is not None
    assert proposal.status is PaperProposalStatus.PENDING
    assert proposal.initial_input.portfolio == fresh_portfolio()
    stored = await service.get_proposal(PROPOSAL_ID)
    assert stored == proposal
    assert stored is not None
    assert type(stored.initial_input.signal.strategy_config) is EmaTrendRsiConfig
    assert await service.get_account("EUR") == make_account(last_activity_at=T0)


@pytest.mark.asyncio
async def test_creation_is_idempotent_per_proposal_id(service: PaperTradingService) -> None:
    proposal = await create_pending(service)
    activity_after_create = await service.get_account("EUR")
    again = await service.create_proposal(PROPOSAL_ID, make_market(), make_limits(), make_policy())
    assert again == PaperCreationResult(proposal=proposal, reasons=(), created=False)
    assert await service.get_account("EUR") == activity_after_create
    with pytest.raises(PaperConflictError):
        await service.create_proposal(
            PROPOSAL_ID, make_market(), make_limits(), make_policy(max_signal_age_seconds=100)
        )
    with pytest.raises(PaperConflictError):
        await service.create_proposal(PROPOSAL_ID, make_market(T1), make_limits(), make_policy())


@pytest.mark.asyncio
async def test_concurrent_creation_with_same_id_across_quote_assets_is_a_conflict(
    service: PaperTradingService,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await service.open_account("USD", INITIAL_CASH, OPENED)
    async with sessions() as session, session.begin():
        await InstrumentRepository(session).add(
            Instrument(
                id=ETH,
                symbol="ETH-USD",
                base_asset="ETH",
                quote_asset="USD",
                market_type=MarketType.CRYPTO_SPOT,
            )
        )

    results = await asyncio.gather(
        service.create_proposal(
            CROSS_QUOTE_PROPOSAL_ID, make_market(), make_limits(), make_policy()
        ),
        service.create_proposal(
            CROSS_QUOTE_PROPOSAL_ID,
            make_market(instrument_id=ETH, base_asset="ETH", quote_asset="USD"),
            make_limits(),
            make_policy(),
        ),
        return_exceptions=True,
    )

    created = [result for result in results if isinstance(result, PaperCreationResult)]
    conflicts = [result for result in results if isinstance(result, PaperConflictError)]
    assert len(created) == 1
    assert created[0].created
    assert len(conflicts) == 1
    assert await service.get_proposal(CROSS_QUOTE_PROPOSAL_ID) == created[0].proposal


@pytest.mark.asyncio
async def test_rejected_creation_stores_nothing(service: PaperTradingService) -> None:
    result = await service.create_proposal(
        PROPOSAL_ID,
        make_market(origin=FeeRateOrigin.PUBLISHED_SCHEDULE),
        make_limits(),
        make_policy(),
    )
    assert result.proposal is None
    assert result.reasons
    assert not result.created
    assert await service.get_proposal(PROPOSAL_ID) is None
    assert await service.get_account("EUR") == make_account()


@pytest.mark.asyncio
async def test_creation_before_the_account_opened_is_refused(
    service: PaperTradingService,
) -> None:
    with pytest.raises(ValueError, match="precede"):
        await service.create_proposal(
            PROPOSAL_ID, make_market(OPENED - timedelta(seconds=1)), make_limits(), make_policy()
        )
    assert await service.get_proposal(PROPOSAL_ID) is None


@pytest.mark.asyncio
async def test_approval_fills_opens_a_position_and_debits_cash_atomically(
    service: PaperTradingService,
) -> None:
    await create_pending(service)
    filled = await service.approve_proposal(PROPOSAL_ID, make_market(T1))

    assert filled.status is PaperProposalStatus.FILLED
    assert filled.fill is not None
    assert filled.fill.total_cost == TOTAL_COST
    assert await service.get_proposal(PROPOSAL_ID) == filled
    assert await service.list_positions("EUR") == [make_position(T1)]
    assert await service.get_account("EUR") == make_account(
        INITIAL_CASH - TOTAL_COST, last_activity_at=T1
    )


@pytest.mark.asyncio
async def test_settled_proposals_return_their_stored_state(service: PaperTradingService) -> None:
    await create_pending(service)
    filled = await service.approve_proposal(PROPOSAL_ID, make_market(T1))

    later = make_market(T1 + timedelta(seconds=1))
    assert await service.approve_proposal(PROPOSAL_ID, later) == filled
    assert await service.cancel_proposal(PROPOSAL_ID, later.evaluated_at) == filled
    assert len(await service.list_positions("EUR")) == 1
    assert await service.get_account("EUR") == make_account(
        INITIAL_CASH - TOTAL_COST, last_activity_at=T1
    )


@pytest.mark.asyncio
async def test_rejected_approval_is_stored_without_a_position(
    service: PaperTradingService,
) -> None:
    await create_pending(service)
    rejected = await service.approve_proposal(PROPOSAL_ID, make_market(T0 + timedelta(seconds=61)))
    assert rejected.status is PaperProposalStatus.REJECTED
    assert rejected.fill is None
    assert await service.get_proposal(PROPOSAL_ID) == rejected
    assert await service.list_positions("EUR") == []
    assert await service.get_account("EUR") == make_account(
        last_activity_at=T0 + timedelta(seconds=61)
    )


@pytest.mark.asyncio
async def test_cancellation_is_stored_and_final(service: PaperTradingService) -> None:
    await create_pending(service)
    cancelled = await service.cancel_proposal(PROPOSAL_ID, T1)
    assert cancelled.status is PaperProposalStatus.CANCELLED
    assert await service.get_proposal(PROPOSAL_ID) == cancelled
    assert await service.approve_proposal(PROPOSAL_ID, make_market(T1)) == cancelled
    assert await service.list_positions("EUR") == []
    assert await service.get_account("EUR") == make_account(last_activity_at=T1)


@pytest.mark.asyncio
async def test_unknown_proposals_are_not_found(service: PaperTradingService) -> None:
    with pytest.raises(PaperProposalNotFoundError):
        await service.approve_proposal(PROPOSAL_ID, make_market(T1))
    with pytest.raises(PaperProposalNotFoundError):
        await service.cancel_proposal(PROPOSAL_ID, T1)
    assert await service.get_proposal(PROPOSAL_ID) is None


@pytest.mark.asyncio
async def test_later_proposals_are_assessed_against_the_stored_portfolio(
    service: PaperTradingService,
) -> None:
    await create_pending(service)
    await service.approve_proposal(PROPOSAL_ID, make_market(T1))
    later = make_market(T1 + timedelta(seconds=1))
    result = await service.create_proposal(OTHER_ID, later, make_limits(), make_policy())

    assert result.proposal is not None, result.reasons
    assert result.proposal.initial_input.portfolio == PortfolioRiskSnapshot(
        quote_asset="EUR",
        equity=D("9900.00802"),
        day_start_equity=INITIAL_CASH,
        available_quote_balance=INITIAL_CASH - TOTAL_COST,
        daily_loss=D("99.99198"),
        open_positions=1,
        instrument_exposure=TOTAL_COST,
    )


@pytest.mark.asyncio
async def test_concurrent_approvals_fill_against_one_consistent_account(
    service: PaperTradingService,
) -> None:
    await create_pending(service, PROPOSAL_ID)
    await create_pending(service, OTHER_ID)

    results = await asyncio.gather(
        service.approve_proposal(PROPOSAL_ID, make_market(T1)),
        service.approve_proposal(OTHER_ID, make_market(T1)),
    )

    filled = [result for result in results if result.status is PaperProposalStatus.FILLED]
    rejected = [result for result in results if result.status is PaperProposalStatus.REJECTED]
    assert len(filled) == 1
    assert len(rejected) == 1
    # The second approval sees the first fill, so its risk terms no longer match.
    assert rejected[0].reasons == ("financial_terms_changed",)
    positions = await service.list_positions("EUR")
    assert [position.proposal_id for position in positions] == [filled[0].proposal_id]
    assert await service.get_account("EUR") == make_account(
        INITIAL_CASH - TOTAL_COST, last_activity_at=T1
    )


@pytest.mark.asyncio
async def test_database_constraints_guard_the_ledger(
    service: PaperTradingService, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await create_pending(service)
    await service.approve_proposal(PROPOSAL_ID, make_market(T1))

    with pytest.raises(IntegrityError, match="ck_paper_positions_entry_amounts"):
        async with sessions() as session, session.begin():
            await session.execute(
                update(PaperPositionRecord)
                .where(PaperPositionRecord.proposal_id == PROPOSAL_ID)
                .values(fee=D("9.09019"))
            )
    with pytest.raises(IntegrityError, match="ck_paper_accounts_non_negative_cash"):
        async with sessions() as session, session.begin():
            await session.execute(
                insert(PaperAccountRecord).values(
                    quote_asset="USDC",
                    initial_cash=D("1"),
                    cash=D("-1"),
                    opened_at=OPENED,
                    last_activity_at=OPENED,
                )
            )
    with pytest.raises(IntegrityError, match="ck_paper_accounts_activity_chronology"):
        async with sessions() as session, session.begin():
            await session.execute(
                update(PaperAccountRecord)
                .where(PaperAccountRecord.quote_asset == "EUR")
                .values(last_activity_at=OPENED - timedelta(seconds=1))
            )
    with pytest.raises(IntegrityError, match="ck_paper_positions_status_fields"):
        async with sessions() as session, session.begin():
            await session.execute(
                update(PaperPositionRecord)
                .where(PaperPositionRecord.proposal_id == PROPOSAL_ID)
                .values(status=PaperPositionStatus.CLOSED.value)
            )
    with pytest.raises(IntegrityError, match="ck_paper_positions_exit_amounts"):
        async with sessions() as session, session.begin():
            await session.execute(
                update(PaperPositionRecord)
                .where(PaperPositionRecord.proposal_id == PROPOSAL_ID)
                .values(
                    status=PaperPositionStatus.CLOSED.value,
                    close_id=DEFAULT_CLOSE_ID,
                    closed_at=T1 + timedelta(seconds=1),
                    price_observed_at=T1,
                    exit_price=D("100"),
                    exit_fee_rate=D("0.01"),
                    exit_notional=D("918.2"),
                    exit_fee=D("9.182"),
                    net_proceeds=D("909.018"),
                    realized_pnl=D("0"),
                    close_snapshot={},
                )
            )
    assert await service.list_positions("EUR") == [make_position(T1)]


@pytest.mark.asyncio
async def test_closing_is_atomic_persisted_exactly_and_summarized(
    service: PaperTradingService,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await create_pending(service)
    filled = await service.approve_proposal(PROPOSAL_ID, make_market(T1))
    assert filled.status is PaperProposalStatus.FILLED
    request = make_close_request()

    result = await service.close_position(PROPOSAL_ID, request)

    assert result.reasons == ()
    assert result.created
    assert result.position is not None
    closed = result.position
    assert closed.status is PaperPositionStatus.CLOSED
    assert closed.close_request == request
    assert closed.exit_price == D("100.05")
    assert closed.exit_notional == D("918.65910")
    assert closed.exit_fee == D("9.1865910")
    assert closed.net_proceeds == D("909.4725090")
    assert closed.realized_pnl == D("-8.6356710")
    assert await service.get_position(PROPOSAL_ID) == closed
    assert await service.list_positions("EUR") == []
    assert await service.list_position_history("EUR") == [closed]
    assert await service.get_proposal(PROPOSAL_ID) == filled
    assert closed.net_proceeds is not None
    assert await service.get_account("EUR") == make_account(
        INITIAL_CASH - TOTAL_COST + closed.net_proceeds,
        last_activity_at=request.evaluated_at,
    )
    summary = await service.get_account_summary("EUR")
    assert summary is not None
    assert summary.open_positions == ()
    assert summary.closed_positions == (closed,)
    assert summary.realized_pnl == closed.realized_pnl

    async with sessions() as session:
        record = await session.get(PaperPositionRecord, PROPOSAL_ID)
        assert record is not None
        assert record.close_snapshot is not None
        assert record.close_snapshot["reference_price"] == "100.05"
        assert record.exit_notional == D("918.65910")


@pytest.mark.asyncio
async def test_close_rejection_changes_nothing_and_does_not_reserve_close_id(
    service: PaperTradingService,
) -> None:
    await create_pending(service)
    await service.approve_proposal(PROPOSAL_ID, make_market(T1))
    before_account = await service.get_account("EUR")
    before_position = await service.get_position(PROPOSAL_ID)
    rejected_request = make_close_request(market_status=MarketStatus.CLOSED)

    rejected = await service.close_position(PROPOSAL_ID, rejected_request)

    assert rejected.position is None
    assert rejected.reasons == ("market_not_open",)
    assert not rejected.created
    assert await service.get_account("EUR") == before_account
    assert await service.get_position(PROPOSAL_ID) == before_position

    accepted = await service.close_position(PROPOSAL_ID, make_close_request())
    assert accepted.created
    assert accepted.position is not None


@pytest.mark.asyncio
async def test_close_is_idempotent_and_conflicting_repeats_are_conflicts(
    service: PaperTradingService,
) -> None:
    await create_pending(service)
    await service.approve_proposal(PROPOSAL_ID, make_market(T1))
    request = make_close_request()
    first = await service.close_position(PROPOSAL_ID, request)
    assert first.created
    account_after = await service.get_account("EUR")

    repeated = await service.close_position(PROPOSAL_ID, request)
    assert repeated.position == first.position
    assert not repeated.created
    assert await service.get_account("EUR") == account_after

    changed_request = make_close_request(reference_price=D("100.10"))
    with pytest.raises(PaperConflictError):
        await service.close_position(PROPOSAL_ID, changed_request)
    different_id = make_close_request(close_id=UUID("00000000-0000-4000-8000-000000000007"))
    with pytest.raises(PaperConflictError):
        await service.close_position(PROPOSAL_ID, different_id)


@pytest.mark.asyncio
async def test_close_id_cannot_be_reused_for_another_position(
    service: PaperTradingService,
) -> None:
    await create_pending(service, PROPOSAL_ID)
    await service.approve_proposal(PROPOSAL_ID, make_market(T1))
    # The second entry is sized against the account after the first fill.
    second_entry_time = T1 + timedelta(seconds=1)
    await service.create_proposal(
        OTHER_ID, make_market(second_entry_time), make_limits(), make_policy()
    )
    await service.approve_proposal(OTHER_ID, make_market(second_entry_time + timedelta(seconds=1)))
    other_before = await service.get_position(OTHER_ID)
    assert other_before is not None
    assert other_before.status is PaperPositionStatus.OPEN
    close_time = second_entry_time + timedelta(seconds=2)
    first = await service.close_position(PROPOSAL_ID, make_close_request(evaluated_at=close_time))
    assert first.created

    with pytest.raises(PaperConflictError):
        await service.close_position(
            OTHER_ID,
            make_close_request(evaluated_at=close_time + timedelta(seconds=1)),
        )
    assert await service.get_position(OTHER_ID) == other_before


@pytest.mark.asyncio
async def test_concurrent_close_id_collision_across_accounts_is_a_conflict(
    service: PaperTradingService,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await service.open_account("USD", INITIAL_CASH, OPENED)
    async with sessions() as session, session.begin():
        await InstrumentRepository(session).add(
            Instrument(
                id=ETH,
                symbol="ETH-USD",
                base_asset="ETH",
                quote_asset="USD",
                market_type=MarketType.CRYPTO_SPOT,
            )
        )
    await create_pending(service, PROPOSAL_ID)
    await service.create_proposal(
        CROSS_QUOTE_PROPOSAL_ID,
        make_market(instrument_id=ETH, base_asset="ETH", quote_asset="USD"),
        make_limits(),
        make_policy(),
    )
    await service.approve_proposal(PROPOSAL_ID, make_market(T1))
    await service.approve_proposal(
        CROSS_QUOTE_PROPOSAL_ID,
        make_market(T1, instrument_id=ETH, base_asset="ETH", quote_asset="USD"),
    )

    original = PaperRepository.position_for_close_id
    ready = 0
    gate = asyncio.Event()

    async def synchronize_lookup(repository: PaperRepository, close_id: UUID) -> UUID | None:
        nonlocal ready
        existing = await original(repository, close_id)
        ready += 1
        if ready == 2:
            gate.set()
        await gate.wait()
        return existing

    monkeypatch.setattr(PaperRepository, "position_for_close_id", synchronize_lookup)
    results = await asyncio.gather(
        service.close_position(PROPOSAL_ID, make_close_request()),
        service.close_position(
            CROSS_QUOTE_PROPOSAL_ID,
            make_close_request(instrument_id=ETH, base_asset="ETH", quote_asset="USD"),
        ),
        return_exceptions=True,
    )

    created = [result for result in results if isinstance(result, PaperCloseResult)]
    conflicts = [result for result in results if isinstance(result, PaperConflictError)]
    assert len(created) == 1
    assert created[0].created
    assert len(conflicts) == 1
    eur_position = await service.get_position(PROPOSAL_ID)
    usd_position = await service.get_position(CROSS_QUOTE_PROPOSAL_ID)
    assert eur_position is not None
    assert usd_position is not None
    assert {eur_position.status, usd_position.status} == {
        PaperPositionStatus.OPEN,
        PaperPositionStatus.CLOSED,
    }


@pytest.mark.asyncio
async def test_account_summary_waits_for_a_running_close_and_sees_its_result(
    service: PaperTradingService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await create_pending(service)
    await service.approve_proposal(PROPOSAL_ID, make_market(T1))
    original_set_cash = PaperRepository.set_cash
    entered = asyncio.Event()
    release = asyncio.Event()

    async def paused_set_cash(repository: PaperRepository, account: PaperAccount) -> None:
        # The close has updated the position and still holds the account lock here.
        entered.set()
        await release.wait()
        await original_set_cash(repository, account)

    original_get_account = PaperRepository.get_account
    read_started = asyncio.Event()
    read_returned = asyncio.Event()

    async def observed_get_account(
        repository: PaperRepository, quote_asset: str, *, lock: bool = False
    ) -> PaperAccount | None:
        read_started.set()
        account = await original_get_account(repository, quote_asset, lock=lock)
        read_returned.set()
        return account

    monkeypatch.setattr(PaperRepository, "set_cash", paused_set_cash)
    close_task = asyncio.create_task(service.close_position(PROPOSAL_ID, make_close_request()))
    summary_task: asyncio.Task[PaperAccountSummary | None] | None = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        # Installed after the close took its account lock, so only the summary is observed.
        monkeypatch.setattr(PaperRepository, "get_account", observed_get_account)
        summary_task = asyncio.create_task(service.get_account_summary("EUR"))
        await asyncio.wait_for(read_started.wait(), timeout=10)
        # The summary has issued its account read. An unlocked read returns at once; a
        # locked read can only return after the held close commits, which needs release.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(read_returned.wait(), timeout=1)
        assert not read_returned.is_set(), "the summary read must wait for the running close"
        assert not summary_task.done()
    finally:
        release.set()
    closed = await asyncio.wait_for(close_task, timeout=10)
    assert summary_task is not None
    summary = await asyncio.wait_for(summary_task, timeout=10)

    assert closed.position is not None
    assert summary is not None
    assert summary.open_positions == ()
    assert summary.closed_positions == (closed.position,)
    assert summary.realized_pnl == closed.position.realized_pnl
    assert summary.account == await service.get_account("EUR")


@pytest.mark.asyncio
async def test_unknown_position_has_a_specific_not_found_error(
    service: PaperTradingService,
) -> None:
    with pytest.raises(PaperPositionNotFoundError):
        await service.close_position(PROPOSAL_ID, make_close_request())
    assert await service.get_account("EUR") == make_account()


@pytest.mark.asyncio
async def test_concurrent_same_close_books_once(
    service: PaperTradingService,
) -> None:
    await create_pending(service)
    await service.approve_proposal(PROPOSAL_ID, make_market(T1))
    request = make_close_request()
    ready = 0
    gate = asyncio.Event()

    async def synchronize_close() -> PaperCloseResult:
        nonlocal ready
        ready += 1
        if ready == 2:
            gate.set()
        await gate.wait()
        return await service.close_position(PROPOSAL_ID, request)

    first, second = await asyncio.gather(synchronize_close(), synchronize_close())
    assert sorted((first.created, second.created)) == [False, True]
    closed = await service.get_position(PROPOSAL_ID)
    assert closed is not None and closed.status is PaperPositionStatus.CLOSED
    assert closed.net_proceeds is not None
    assert await service.get_account("EUR") == make_account(
        INITIAL_CASH - TOTAL_COST + closed.net_proceeds,
        last_activity_at=request.evaluated_at,
    )


@pytest.mark.asyncio
async def test_concurrent_close_and_approval_are_serialized_by_account(
    service: PaperTradingService,
) -> None:
    await create_pending(service, PROPOSAL_ID)
    await service.approve_proposal(PROPOSAL_ID, make_market(T1))
    pending_time = T1 + timedelta(seconds=1)
    await service.create_proposal(OTHER_ID, make_market(pending_time), make_limits(), make_policy())
    simultaneous_time = pending_time + timedelta(seconds=1)
    close_request = make_close_request(
        evaluated_at=simultaneous_time,
        price_observed_at=simultaneous_time,
    )
    ready = 0
    gate = asyncio.Event()

    async def wait_for_both() -> None:
        nonlocal ready
        ready += 1
        if ready == 2:
            gate.set()
        await gate.wait()

    async def close_after_barrier() -> PaperCloseResult:
        await wait_for_both()
        return await service.close_position(PROPOSAL_ID, close_request)

    async def approve_after_barrier() -> PaperProposal:
        await wait_for_both()
        return await service.approve_proposal(OTHER_ID, make_market(simultaneous_time))

    close_result, approval = await asyncio.gather(
        close_after_barrier(),
        approve_after_barrier(),
    )
    assert close_result.created
    assert close_result.position is not None
    assert approval.status in (PaperProposalStatus.FILLED, PaperProposalStatus.REJECTED)
    if approval.status is PaperProposalStatus.REJECTED:
        assert approval.reasons == ("financial_terms_changed",)
    open_positions = await service.list_positions("EUR")
    if approval.status is PaperProposalStatus.FILLED:
        assert [position.proposal_id for position in open_positions] == [OTHER_ID]
    else:
        assert open_positions == []
    assert close_result.position.net_proceeds is not None
    expected_cash = INITIAL_CASH - TOTAL_COST + close_result.position.net_proceeds
    if approval.status is PaperProposalStatus.FILLED:
        assert approval.fill is not None
        expected_cash -= approval.fill.total_cost
    account = await service.get_account("EUR")
    assert account is not None
    assert account.cash == expected_cash
    assert account.last_activity_at == simultaneous_time


@pytest.mark.asyncio
async def test_failed_cash_write_rolls_back_position_close(
    service: PaperTradingService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await create_pending(service)
    await service.approve_proposal(PROPOSAL_ID, make_market(T1))

    async def fail_set_cash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("injected failure after position update")

    monkeypatch.setattr(PaperRepository, "set_cash", fail_set_cash)
    with pytest.raises(RuntimeError, match="injected failure"):
        await service.close_position(PROPOSAL_ID, make_close_request())

    position = await service.get_position(PROPOSAL_ID)
    assert position is not None and position.status is PaperPositionStatus.OPEN
    assert await service.get_account("EUR") == make_account(
        INITIAL_CASH - TOTAL_COST, last_activity_at=T1
    )


@pytest.mark.asyncio
async def test_watermark_rejects_replayed_close_price_across_positions(
    service: PaperTradingService,
) -> None:
    await create_pending(service, PROPOSAL_ID)
    await service.approve_proposal(PROPOSAL_ID, make_market(T1))
    second_entry_time = T1 + timedelta(seconds=1)
    await service.create_proposal(
        OTHER_ID, make_market(second_entry_time), make_limits(), make_policy()
    )
    await service.approve_proposal(OTHER_ID, make_market(second_entry_time + timedelta(seconds=1)))
    other_before = await service.get_position(OTHER_ID)
    assert other_before is not None
    observed_at = second_entry_time + timedelta(seconds=2)
    first_request = make_close_request(
        close_id=DEFAULT_CLOSE_ID, evaluated_at=observed_at, price_observed_at=observed_at
    )
    assert (await service.close_position(PROPOSAL_ID, first_request)).created

    replay = make_close_request(
        close_id=UUID("00000000-0000-4000-8000-000000000008"),
        evaluated_at=observed_at + timedelta(seconds=1),
        price_observed_at=observed_at,
    )
    result = await service.close_position(OTHER_ID, replay)
    assert result.position is None
    assert result.reasons == ("price_not_newer",)
    assert await service.get_position(OTHER_ID) == other_before


@pytest.mark.asyncio
async def test_activity_watermark_rejects_older_create_approval_cancel_and_close(
    service: PaperTradingService,
) -> None:
    await create_pending(service, PROPOSAL_ID)
    await service.create_proposal(OTHER_ID, make_market(T1), make_limits(), make_policy())
    earlier = T1 - timedelta(microseconds=1)
    with pytest.raises(ValueError, match="last account activity"):
        await service.approve_proposal(PROPOSAL_ID, make_market(earlier))
    with pytest.raises(ValueError, match="last account activity"):
        await service.cancel_proposal(PROPOSAL_ID, earlier)
    with pytest.raises(ValueError, match="last account activity"):
        await service.create_proposal(
            UUID("00000000-0000-4000-8000-000000000009"),
            make_market(earlier),
            make_limits(),
            make_policy(),
        )


@pytest.mark.asyncio
async def test_close_rejects_time_before_account_activity(
    service: PaperTradingService,
) -> None:
    await create_pending(service)
    await service.approve_proposal(PROPOSAL_ID, make_market(T1))
    await service.create_proposal(
        OTHER_ID, make_market(T1 + timedelta(seconds=1)), make_limits(), make_policy()
    )

    with pytest.raises(ValueError, match="last account activity"):
        await service.close_position(
            PROPOSAL_ID,
            make_close_request(
                evaluated_at=T1,
                price_observed_at=T1,
            ),
        )

    assert await service.get_position(PROPOSAL_ID) == make_position(T1)
    assert await service.get_account("EUR") == make_account(
        INITIAL_CASH - TOTAL_COST,
        last_activity_at=T1 + timedelta(seconds=1),
    )


@pytest.mark.asyncio
async def test_approval_after_close_does_not_reopen_the_filled_position(
    service: PaperTradingService,
) -> None:
    await create_pending(service)
    filled = await service.approve_proposal(PROPOSAL_ID, make_market(T1))
    close_request = make_close_request()
    close_result = await service.close_position(PROPOSAL_ID, close_request)
    assert close_result.created

    later = close_request.evaluated_at + timedelta(seconds=1)
    assert await service.approve_proposal(PROPOSAL_ID, make_market(later)) == filled
    assert await service.list_positions("EUR") == []
    position = await service.get_position(PROPOSAL_ID)
    assert position is not None
    assert position.status is PaperPositionStatus.CLOSED


@pytest.mark.asyncio
async def test_exit_is_not_blocked_by_entry_daily_loss_or_position_limit(
    service: PaperTradingService,
) -> None:
    await create_pending(service)
    filled = await service.approve_proposal(PROPOSAL_ID, make_market(T1))
    assert filled.status is PaperProposalStatus.FILLED

    # With one open position and its stop loss counted, these limits block any new entry.
    restrictive = make_limits().model_copy(
        update={"max_daily_loss_fraction": D("0.00001"), "max_open_positions": 1}
    )
    entry_time = T1 + timedelta(seconds=1)
    blocked = await service.create_proposal(
        OTHER_ID, make_market(entry_time), restrictive, make_policy()
    )
    assert blocked.proposal is None
    assert blocked.reasons

    closed = await service.close_position(
        PROPOSAL_ID, make_close_request(evaluated_at=entry_time + timedelta(seconds=1))
    )
    assert closed.created
    assert closed.position is not None


def _run_migration(sync_connection: Connection, filename: str, action: str) -> None:
    migration_path = Path(__file__).parents[1] / "migrations" / "versions" / filename
    spec = importlib.util.spec_from_file_location(
        f"paper_migration_test_{migration_path.stem}", migration_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    context = MigrationContext.configure(sync_connection)
    with Operations.context(context):
        getattr(module, action)()


def _run_legacy_migrations(sync_connection: Connection) -> None:
    for filename in (
        "0001_create_market_data_tables.py",
        "0002_create_signals_table.py",
        "0003_create_paper_trading_tables.py",
    ):
        _run_migration(sync_connection, filename, "upgrade")


@pytest.mark.asyncio
async def test_real_0003_to_0004_migration_backfills_and_guards_downgrade() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    schema = f"migration_{uuid4().hex}"
    admin = create_async_engine(url)
    engine = create_async_engine(
        url,
        connect_args={"server_settings": {"timezone": "UTC", "search_path": schema}},
    )
    instrument_id = UUID("00000000-0000-4000-8000-000000000101")
    proposal_id = UUID("00000000-0000-4000-8000-000000000102")
    opened_at = datetime(2026, 1, 1, tzinfo=UTC)
    created_at = opened_at + timedelta(seconds=1)
    updated_at = opened_at + timedelta(seconds=5)
    filled_at = opened_at + timedelta(seconds=3)
    closed_at = opened_at + timedelta(seconds=8)
    try:
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as connection:
            await connection.run_sync(_run_legacy_migrations)
            await connection.execute(
                text(
                    "INSERT INTO instruments "
                    "(id, symbol, base_asset, quote_asset, market_type, is_active) "
                    "VALUES (:id, 'BTC-EUR', 'BTC', 'EUR', 'crypto_spot', true)"
                ),
                {"id": instrument_id},
            )
            await connection.execute(
                text(
                    "INSERT INTO paper_accounts "
                    "(quote_asset, initial_cash, cash, opened_at) "
                    "VALUES ('EUR', 1000, 900, :opened), ('USD', 2000, 2000, :opened)"
                ),
                {"opened": opened_at},
            )
            await connection.execute(
                text(
                    "INSERT INTO paper_proposals "
                    "(proposal_id, quote_asset, instrument_id, source, status, "
                    "created_at, updated_at, snapshot) "
                    "VALUES (:id, 'EUR', :instrument_id, 'bitvavo', 'filled', "
                    ":created, :updated, CAST(:snapshot AS jsonb))"
                ),
                {
                    "id": proposal_id,
                    "instrument_id": instrument_id,
                    "created": created_at,
                    "updated": updated_at,
                    "snapshot": json.dumps({}),
                },
            )
            await connection.execute(
                text(
                    "INSERT INTO paper_positions "
                    "(proposal_id, quote_asset, instrument_id, source, filled_at, quantity, "
                    "entry_price, fee_rate, notional, fee, total_cost, stop_fill, stop_value) "
                    "VALUES (:proposal, 'EUR', :instrument, 'bitvavo', :filled, "
                    "2, 10, 0.01, 20, 0.2, 20.2, 8, 15.84)"
                ),
                {
                    "proposal": proposal_id,
                    "instrument": instrument_id,
                    "filled": filled_at,
                },
            )

            await connection.run_sync(
                lambda sync_connection: _run_migration(
                    sync_connection, "0004_close_paper_positions.py", "upgrade"
                )
            )
            migrated = (
                await connection.execute(
                    text(
                        "SELECT status, total_cost FROM paper_positions "
                        "WHERE proposal_id = :proposal"
                    ),
                    {"proposal": proposal_id},
                )
            ).one()
            activity = (
                await connection.execute(
                    text(
                        "SELECT quote_asset, last_activity_at FROM paper_accounts "
                        "ORDER BY quote_asset"
                    )
                )
            ).all()
            assert tuple(migrated) == ("open", D("20.2"))
            assert [tuple(row) for row in activity] == [("EUR", updated_at), ("USD", opened_at)]

            await connection.run_sync(
                lambda sync_connection: _run_migration(
                    sync_connection, "0004_close_paper_positions.py", "downgrade"
                )
            )
            preserved: Decimal = (
                await connection.execute(
                    text("SELECT total_cost FROM paper_positions WHERE proposal_id = :proposal"),
                    {"proposal": proposal_id},
                )
            ).scalar_one()
            assert preserved == D("20.2")

            await connection.run_sync(
                lambda sync_connection: _run_migration(
                    sync_connection, "0004_close_paper_positions.py", "upgrade"
                )
            )
            await connection.execute(
                text(
                    "UPDATE paper_positions SET status = 'closed', close_id = :close_id, "
                    "closed_at = :closed, price_observed_at = :closed, exit_price = 10, "
                    "exit_fee_rate = 0.01, exit_notional = 20, exit_fee = 0.2, "
                    "net_proceeds = 19.8, realized_pnl = -0.4, "
                    "close_snapshot = CAST(:snapshot AS jsonb) "
                    "WHERE proposal_id = :proposal"
                ),
                {
                    "close_id": uuid4(),
                    "closed": closed_at,
                    "snapshot": json.dumps({}),
                    "proposal": proposal_id,
                },
            )
            with pytest.raises(RuntimeError, match="closed positions exist"):
                await connection.run_sync(
                    lambda sync_connection: _run_migration(
                        sync_connection, "0004_close_paper_positions.py", "downgrade"
                    )
                )
            remains = (
                await connection.execute(
                    text(
                        "SELECT status, close_id, total_cost FROM paper_positions "
                        "WHERE proposal_id = :proposal"
                    ),
                    {"proposal": proposal_id},
                )
            ).one()
            assert remains[0] == "closed"
            assert remains[1] is not None
            assert remains[2] == D("20.2")
            account_after_guard = (
                await connection.execute(
                    text(
                        "SELECT cash, last_activity_at FROM paper_accounts "
                        "WHERE quote_asset = 'EUR'"
                    )
                )
            ).one()
            assert tuple(account_after_guard) == (D("900"), updated_at)
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()
