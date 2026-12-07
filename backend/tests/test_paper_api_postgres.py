"""Real transactions with fake market sources; TEST_DATABASE_URL must be disposable."""

import asyncio
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_paper_api import (
    HEADERS,
    MAPPING,
    ROOT,
    RunningPaperGate,
    create_body,
    harness,
    paper_settings,
)
from test_paper_trading_service import (
    INITIAL_CASH,
    OPENED,
    PROPOSAL_ID,
    T0,
    TOTAL_COST,
    make_limits,
    make_market,
    make_policy,
)
from test_paper_trading_service import sessions as postgres_sessions

from app.application import create_app
from app.core.config import Settings
from app.domain.market import InstrumentId, TimeFrame
from app.infrastructure.persistence import InstrumentRepository, SignalRepository
from app.paper_trading.gateway import PaperGateway
from app.paper_trading.inputs import (
    PaperInputsUnavailableError,
    RepositoryPaperInputStore,
    SignalKey,
)
from app.paper_trading.service import PaperTradingService

pytestmark = pytest.mark.asyncio
sessions = postgres_sessions


async def test_exact_signal_lookup_uses_all_six_fields_and_concrete_config(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    signal = make_market().signal
    async with sessions() as session, session.begin():
        await SignalRepository(session).add_signals([signal], uuid4())
    store = RepositoryPaperInputStore(sessions)
    key = SignalKey.of(signal)
    assert await store.get_signal(key) == signal
    for update in (
        {"instrument_id": InstrumentId(uuid4())},
        {"source": "other"},
        {"timeframe": TimeFrame.M5},
        {"candle_open_time": key.candle_open_time - timedelta(minutes=1)},
        {"strategy_id": "different"},
        {"strategy_version": "different"},
    ):
        assert await store.get_signal(key.model_copy(update=update)) is None


@pytest.mark.parametrize("concurrent", [False, True])
async def test_api_creation_to_atomic_simulated_fill(
    sessions: async_sessionmaker[AsyncSession], settings: Settings, concurrent: bool
) -> None:
    service = PaperTradingService(sessions)
    await service.open_account("EUR", INITIAL_CASH, OPENED)
    async with sessions() as session, session.begin():
        await InstrumentRepository(session).add_provider_mapping(MAPPING)
        await SignalRepository(session).add_signals([make_market().signal], uuid4())
    fake = harness()
    gateway = PaperGateway(
        service=service,
        store=RepositoryPaperInputStore(sessions),
        quotes=fake.quotes,
        fees=fake.fees,
        rules=fake.rules,
        source="bitvavo",
        limits=make_limits(),
        policy=make_policy(),
        timeout_seconds=1,
        clock=lambda: fake.now,
    )
    app = create_app(paper_settings(settings))
    app.state.paper_gateway = gateway
    app.state.runtime_controller = RunningPaperGate()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", headers=HEADERS
    ) as client:
        fake.quotes.get_quote.return_value = make_market().ticker.model_copy(
            update={"timestamp": T0 - timedelta(seconds=61)}
        )
        refused = await client.post(f"{ROOT}/proposals", json=create_body())
        assert refused.status_code == 422
        assert await service.get_proposal(PROPOSAL_ID) is None
        unchanged = await service.get_account("EUR")
        assert unchanged is not None and unchanged.cash == INITIAL_CASH
        assert await service.list_positions("EUR") == []
        fake.quotes.get_quote.return_value = make_market().ticker
        created = await client.post(f"{ROOT}/proposals", json=create_body())
        assert created.status_code == 201
        assert "fill" not in created.json()
        assert await service.list_positions("EUR") == []
        account = await service.get_account("EUR")
        assert account is not None and account.cash == INITIAL_CASH
        before = await service.get_proposal(PROPOSAL_ID)
        fake.quotes.get_quote.side_effect = PaperInputsUnavailableError("synthetic outage")
        unavailable = await client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve")
        assert unavailable.status_code == 503
        assert await service.get_proposal(PROPOSAL_ID) == before
        assert await service.get_account("EUR") == account
        assert await service.list_positions("EUR") == []
        fake.quotes.get_quote.side_effect = None
        fake.now = T0 + timedelta(seconds=1)
        if concurrent:
            # Both requests must reach the pending provider stage before either writes.
            barrier = asyncio.Barrier(2)
            ticker = make_market().ticker

            async def synchronized_quote(*args: object) -> object:
                await barrier.wait()
                return ticker

            fake.quotes.get_quote.side_effect = synchronized_quote
            responses = list(
                await asyncio.gather(
                    client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve"),
                    client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve"),
                )
            )
        else:
            responses = [await client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve")]
        assert all(response.status_code == 200 for response in responses)
        assert all(response.json()["status"] == "filled" for response in responses)
        assert all(response.json() == responses[0].json() for response in responses)
        positions = await service.list_positions("EUR")
        assert len(positions) == 1
        account = await service.get_account("EUR")
        assert account is not None and account.cash == INITIAL_CASH - TOTAL_COST
        saved = await service.get_proposal(PROPOSAL_ID)
        assert saved is not None and saved.fill is not None
        assert saved.fill.total_cost == TOTAL_COST
        summary = await client.get(f"{ROOT}/accounts/EUR")
        assert summary.status_code == 200
        assert Decimal(summary.json()["cash"]) == account.cash
        assert summary.json()["open_positions"] == 1
        assert summary.json()["closed_positions"] == 0
        assert summary.json()["realized_pnl"] == "0"
        count = fake.quotes.get_quote.await_count
        assert (await client.post(f"{ROOT}/proposals/{PROPOSAL_ID}/approve")).status_code == 200
        assert fake.quotes.get_quote.await_count == count
