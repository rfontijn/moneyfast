"""Persistent paper administration.

The ledger tests are offline. The service tests need TEST_DATABASE_URL
(postgresql+asyncpg://...) and are skipped without it.
"""

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy import text, update
from sqlalchemy.dialects.postgresql import insert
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
)
from app.paper_trading import (
    PaperAccount,
    PaperLedgerError,
    PaperPosition,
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
    PaperConflictError,
    PaperCreationResult,
    PaperMarketSnapshot,
    PaperProposalNotFoundError,
    PaperTradingService,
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


def make_account(cash: Decimal = INITIAL_CASH, opened_at: datetime = OPENED) -> PaperAccount:
    return PaperAccount(
        quote_asset="EUR", initial_cash=INITIAL_CASH, cash=cash, opened_at=opened_at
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
    account = PaperAccount(quote_asset="EUR", initial_cash=D("2"), cash=D("0"), opened_at=OPENED)
    with pytest.raises(PaperLedgerError, match="equity"):
        portfolio_snapshot(account, [worthless], BTC, T1)


def test_creation_result_is_either_a_proposal_or_reasons() -> None:
    with pytest.raises(ValidationError):
        PaperCreationResult(proposal=None, reasons=(), created=False)
    with pytest.raises(ValidationError):
        PaperCreationResult(proposal=filled_proposal(), reasons=(), created=True)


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


@pytest.mark.asyncio
async def test_creation_is_idempotent_per_proposal_id(service: PaperTradingService) -> None:
    proposal = await create_pending(service)
    again = await service.create_proposal(PROPOSAL_ID, make_market(), make_limits(), make_policy())
    assert again == PaperCreationResult(proposal=proposal, reasons=(), created=False)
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
    assert await service.get_account("EUR") == make_account(INITIAL_CASH - TOTAL_COST)


@pytest.mark.asyncio
async def test_settled_proposals_return_their_stored_state(service: PaperTradingService) -> None:
    await create_pending(service)
    filled = await service.approve_proposal(PROPOSAL_ID, make_market(T1))

    later = make_market(T1 + timedelta(seconds=1))
    assert await service.approve_proposal(PROPOSAL_ID, later) == filled
    assert await service.cancel_proposal(PROPOSAL_ID, later.evaluated_at) == filled
    assert len(await service.list_positions("EUR")) == 1
    assert await service.get_account("EUR") == make_account(INITIAL_CASH - TOTAL_COST)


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
    assert await service.get_account("EUR") == make_account()


@pytest.mark.asyncio
async def test_cancellation_is_stored_and_final(service: PaperTradingService) -> None:
    await create_pending(service)
    cancelled = await service.cancel_proposal(PROPOSAL_ID, T1)
    assert cancelled.status is PaperProposalStatus.CANCELLED
    assert await service.get_proposal(PROPOSAL_ID) == cancelled
    assert await service.approve_proposal(PROPOSAL_ID, make_market(T1)) == cancelled
    assert await service.list_positions("EUR") == []
    assert await service.get_account("EUR") == make_account()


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
    assert await service.get_account("EUR") == make_account(INITIAL_CASH - TOTAL_COST)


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
                    quote_asset="USDC", initial_cash=D("1"), cash=D("-1"), opened_at=OPENED
                )
            )
    assert await service.list_positions("EUR") == [make_position(T1)]
