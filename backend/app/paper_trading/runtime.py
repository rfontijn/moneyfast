"""Feature-gated wiring. Providers only open connections during authenticated commands."""

import logging
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import ConfigurationError, Settings
from app.market_data.instrument_resolver import RepositoryProviderMappingLookup
from app.market_data.providers.bitvavo.paper_inputs import EXCHANGE_URL, BitvavoPaperInputs
from app.market_data.providers.bitvavo.trading_rules import BitvavoTradingRulesProvider
from app.market_data.transport import WebsocketsTransport
from app.paper_trading.gateway import PaperGateway
from app.paper_trading.inputs import RepositoryPaperInputStore
from app.paper_trading.service import PaperTradingService


def utc_now() -> datetime:
    return datetime.now(UTC)


def create_paper_gateway(
    settings: Settings, sessions: async_sessionmaker[AsyncSession]
) -> PaperGateway:
    if (
        not settings.paper_trading_api_enabled
        or settings.paper_trading_provider != "bitvavo"
        or settings.paper_trading_risk_limits is None
        or settings.paper_trading_policy is None
        or settings.paper_trading_timeout_seconds is None
        or settings.paper_bitvavo_api_key is None
        or settings.paper_bitvavo_api_secret is None
    ):
        raise ConfigurationError("Paper API configuration is incomplete")
    timeout = settings.paper_trading_timeout_seconds
    # Frame logging at DEBUG would expose authentication frames. This isolated logger
    # never propagates and isn't reconfigured by application logging configuration.
    private_logger = logging.Logger("paper.private_transport")
    private_logger.disabled = True
    private_logger.propagate = False
    transport = WebsocketsTransport(open_timeout=timeout, logger=private_logger)
    provider = BitvavoPaperInputs(
        transport=transport,
        api_key=settings.paper_bitvavo_api_key,
        api_secret=settings.paper_bitvavo_api_secret,
        timeout_seconds=timeout,
        clock=utc_now,
    )
    return PaperGateway(
        service=PaperTradingService(sessions),
        store=RepositoryPaperInputStore(sessions),
        quotes=provider,
        fees=provider,
        rules=BitvavoTradingRulesProvider(
            url=EXCHANGE_URL,
            transport=transport,
            mappings=RepositoryProviderMappingLookup(sessions),
            connect_timeout=timeout,
            response_timeout=timeout,
            clock=utc_now,
        ),
        source="bitvavo",
        limits=settings.paper_trading_risk_limits,
        policy=settings.paper_trading_policy,
        timeout_seconds=timeout,
        clock=utc_now,
    )
