"""Feature-gated wiring of the live operator API and worker (TASK-025E1, TASK-025E2).

Order submission stays closed by the code gate ``LIVE_ORDER_SUBMISSION_VERIFIED``; this wiring
never opens it. The worker reads and reconciles while the live API is enabled.
"""

import logging
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import ConfigurationError, Settings
from app.live_trading.bitvavo.account_stream import BitvavoAccountStream
from app.live_trading.bitvavo.client import BitvavoOrderReader
from app.live_trading.bitvavo.market_terms import BitvavoMarketTermsProvider
from app.live_trading.bitvavo.order_writer import BitvavoOrderWriter
from app.live_trading.execution import LiveExecutionConfig, LiveExecutionService
from app.live_trading.gateway import LiveGateway
from app.live_trading.history_reconciliation import HistoryScanner
from app.live_trading.reconciliation import OrderReconciler
from app.live_trading.service import LiveTradingLedger
from app.live_trading.worker import AccountStream, LiveWorker, Requester
from app.market_data.instrument_resolver import RepositoryProviderMappingLookup
from app.market_data.providers.bitvavo.paper_inputs import EXCHANGE_URL, BitvavoPaperInputs
from app.market_data.providers.bitvavo.trading_rules import BitvavoTradingRulesProvider
from app.market_data.transport import WebsocketsTransport
from app.paper_trading.inputs import RepositoryPaperInputStore
from app.risk.engine import RiskEngine


def utc_now() -> datetime:
    return datetime.now(UTC)


class LiveRuntime:
    """The live gateway and its worker; start before serving, stop before the database."""

    def __init__(self, gateway: LiveGateway, worker: LiveWorker) -> None:
        self.gateway = gateway
        self.worker = worker

    async def start(self) -> None:
        await self.worker.start()

    async def stop(self) -> None:
        try:
            await self.worker.stop()
        finally:
            await self.gateway.aclose()


def create_live_runtime(
    settings: Settings, sessions: async_sessionmaker[AsyncSession]
) -> LiveRuntime:
    if (
        not settings.live_trading_api_enabled
        or settings.live_trading_risk_limits is None
        or settings.live_trading_timeout_seconds is None
        or settings.live_trading_operator_id is None
        or settings.live_trading_operator_name is None
        or settings.live_bitvavo_api_key is None
        or settings.live_bitvavo_api_secret is None
        or not settings.live_trading_markets
    ):
        raise ConfigurationError("Live API configuration is incomplete")
    timeout = settings.live_trading_timeout_seconds
    # Frame logging at DEBUG would expose authentication frames. This isolated logger
    # never propagates and isn't reconfigured by application logging configuration.
    private_logger = logging.Logger("live.private_transport")
    private_logger.disabled = True
    private_logger.propagate = False
    transport = WebsocketsTransport(open_timeout=timeout, logger=private_logger)
    inputs = BitvavoPaperInputs(
        transport=transport,
        api_key=settings.live_bitvavo_api_key,
        api_secret=settings.live_bitvavo_api_secret,
        timeout_seconds=timeout,
        clock=utc_now,
    )
    writer = BitvavoOrderWriter(
        api_key=settings.live_bitvavo_api_key,
        api_secret=settings.live_bitvavo_api_secret,
        clock=utc_now,
        timeout_seconds=timeout,
    )
    market_terms = BitvavoMarketTermsProvider(clock=utc_now, timeout_seconds=timeout)
    reader = BitvavoOrderReader(
        api_key=settings.live_bitvavo_api_key,
        api_secret=settings.live_bitvavo_api_secret,
        clock=utc_now,
        timeout_seconds=timeout,
    )
    ledger = LiveTradingLedger(sessions, utc_now)
    markets = settings.live_trading_markets
    api_key, api_secret = settings.live_bitvavo_api_key, settings.live_bitvavo_api_secret

    def account_stream(requester: Requester) -> AccountStream:
        return BitvavoAccountStream(
            api_key=api_key,
            api_secret=api_secret,
            markets=markets,
            requester=requester,
            clock=utc_now,
        )

    risk_engine = RiskEngine(settings.live_trading_risk_limits)
    execution = LiveExecutionService(
        ledger,
        writer,
        market_terms,
        risk_engine,
        utc_now,
        config=LiveExecutionConfig(
            enabled=settings.live_trading_api_enabled,
            operator_id=settings.live_trading_operator_id,
        ),
    )
    worker = LiveWorker(
        execution=execution,
        ledger=ledger,
        reconciler=OrderReconciler(ledger, reader, utc_now),
        clock=utc_now,
        markets=markets,
        # The same fixed operatorId as every order (B-13); best-effort discovery (B-10).
        history=HistoryScanner(
            ledger, reader, utc_now, operator_id=settings.live_trading_operator_id
        ),
        account_stream=account_stream,
    )
    gateway = LiveGateway(
        ledger=ledger,
        execution=execution,
        store=RepositoryPaperInputStore(sessions),
        quotes=inputs,
        fees=inputs,
        rules=BitvavoTradingRulesProvider(
            url=EXCHANGE_URL,
            transport=transport,
            mappings=RepositoryProviderMappingLookup(sessions),
            connect_timeout=timeout,
            response_timeout=timeout,
            clock=utc_now,
        ),
        market_terms=market_terms,
        risk_engine=risk_engine,
        approved_by=settings.live_trading_operator_name,
        operator_id=settings.live_trading_operator_id,
        source="bitvavo",
        markets=markets,
        timeout_seconds=timeout,
        clock=utc_now,
        closers=(writer.aclose, market_terms.aclose, reader.aclose),
        on_submission=worker.notify_submission,
    )
    return LiveRuntime(gateway, worker)
