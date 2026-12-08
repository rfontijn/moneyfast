"""Feature-gated wiring of the live operator API (TASK-025E1).

Providers only open connections during authenticated commands. Order submission stays closed
by the code gate ``LIVE_ORDER_SUBMISSION_VERIFIED``; this wiring never opens it.
"""

import logging
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import ConfigurationError, Settings
from app.live_trading.bitvavo.market_terms import BitvavoMarketTermsProvider
from app.live_trading.bitvavo.order_writer import BitvavoOrderWriter
from app.live_trading.execution import LiveExecutionConfig, LiveExecutionService
from app.live_trading.gateway import LiveGateway
from app.live_trading.service import LiveTradingLedger
from app.market_data.instrument_resolver import RepositoryProviderMappingLookup
from app.market_data.providers.bitvavo.paper_inputs import EXCHANGE_URL, BitvavoPaperInputs
from app.market_data.providers.bitvavo.trading_rules import BitvavoTradingRulesProvider
from app.market_data.transport import WebsocketsTransport
from app.paper_trading.inputs import RepositoryPaperInputStore
from app.risk.engine import RiskEngine


def utc_now() -> datetime:
    return datetime.now(UTC)


def create_live_gateway(
    settings: Settings, sessions: async_sessionmaker[AsyncSession]
) -> LiveGateway:
    if (
        not settings.live_trading_api_enabled
        or settings.live_trading_risk_limits is None
        or settings.live_trading_timeout_seconds is None
        or settings.live_trading_operator_id is None
        or settings.live_trading_operator_name is None
        or settings.live_bitvavo_api_key is None
        or settings.live_bitvavo_api_secret is None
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
    ledger = LiveTradingLedger(sessions, utc_now)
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
    return LiveGateway(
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
        timeout_seconds=timeout,
        clock=utc_now,
        closers=(writer.aclose, market_terms.aclose),
    )
