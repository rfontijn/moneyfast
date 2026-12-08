"""Current Bitvavo market terms for live orders (TASK-025D2), read via the public REST API.

One fixed public request: ``GET /v2/markets?market=<market>`` (Get markets, TASK-025D0 S2).
No credentials or account data are involved. Field mapping to ``LiveMarketTerms``:

* ``status == "trading"`` -> ``trading``; any other status is not trading.
* ``tickSize``, ``quantityDecimals``, ``minOrderInBaseAsset`` and ``minOrderInQuoteAsset`` are
  required and positive (``quantityDecimals`` may be zero).
* ``orderTypes`` is required; ``limit`` and ``stopLoss`` map to ``limit`` and ``stop_loss``,
  all other types are ignored.

Every missing or malformed field fails closed with ``MarketTermsUnavailableError``: there is no
default, cache or stale fallback. ``observed_at`` is read after the response was received.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Final, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictStr, TypeAdapter, ValidationError

from app.live_trading.bitvavo.client import BASE_URL
from app.live_trading.bitvavo.mapping import decode_json
from app.live_trading.models import LiveMarketTerms, LiveOrderType, Market
from app.market_data.providers.bitvavo.trading_rules import (
    PositiveBitvavoDecimal,
    QuantityDecimals,
)

MARKETS_PATH: Final = "/v2/markets"
ORDER_TYPES: Final[dict[str, LiveOrderType]] = {"limit": "limit", "stopLoss": "stop_loss"}
_MARKET: TypeAdapter[str] = TypeAdapter(Market)
logger = logging.getLogger(__name__)


class MarketTermsUnavailableError(ValueError):
    """Current market terms could not be established; no order may be placed."""


class _MarketWire(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    market: StrictStr
    status: StrictStr
    tick_size: PositiveBitvavoDecimal = Field(alias="tickSize")
    quantity_decimals: QuantityDecimals = Field(alias="quantityDecimals")
    min_base: PositiveBitvavoDecimal = Field(alias="minOrderInBaseAsset")
    min_quote: PositiveBitvavoDecimal = Field(alias="minOrderInQuoteAsset")
    order_types: list[StrictStr] = Field(alias="orderTypes")


class BitvavoMarketTermsProvider:
    """``MarketTermsProvider`` for Bitvavo. Not wired to any runtime (025E)."""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        timeout_seconds: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not timeout_seconds > 0:
            raise ValueError("timeout_seconds must be positive")
        self._clock = clock
        self._client = httpx.AsyncClient(
            base_url=BASE_URL,
            transport=transport,
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def market_terms(self, market: str) -> LiveMarketTerms:
        try:
            checked = _MARKET.validate_python(market, strict=True)
        except ValidationError:
            raise MarketTermsUnavailableError("invalid market") from None
        try:
            response = await self._client.get(MARKETS_PATH, params={"market": checked})
        except httpx.HTTPError as error:
            logger.warning(
                "bitvavo market terms unavailable",
                extra={"market": checked, "error_type": type(error).__name__},
            )
            raise MarketTermsUnavailableError("market terms request failed") from None
        observed_at = self._clock()
        if response.status_code != 200:
            raise MarketTermsUnavailableError(f"market terms HTTP {response.status_code}")
        return parse_market_terms(response.content, market=checked, observed_at=observed_at)


def parse_market_terms(content: bytes, *, market: str, observed_at: datetime) -> LiveMarketTerms:
    """Map one Get markets response for ``market``; fail closed on anything unexpected."""
    try:
        payload = decode_json(content)
    except ValueError, RecursionError:
        raise MarketTermsUnavailableError("market terms are not valid JSON") from None
    entries = payload if isinstance(payload, list) else [payload]
    if len(entries) != 1 or not isinstance(entries[0], dict):
        raise MarketTermsUnavailableError("expected exactly one market object")
    try:
        wire = _MarketWire.model_validate(entries[0])
    except ValidationError as error:
        # Report only field locations; never the offending values.
        fields = sorted({".".join(str(part) for part in item["loc"]) for item in error.errors()})
        raise MarketTermsUnavailableError("invalid market terms: " + ", ".join(fields)) from None
    if wire.market != market:
        raise MarketTermsUnavailableError("response is for another market")
    try:
        return LiveMarketTerms(
            market=market,
            observed_at=observed_at,
            trading=wire.status == "trading",
            tick_size=wire.tick_size,
            quantity_decimals=wire.quantity_decimals,
            min_base=wire.min_base,
            min_quote=wire.min_quote,
            order_types=frozenset(
                ORDER_TYPES[name] for name in wire.order_types if name in ORDER_TYPES
            ),
        )
    except ValidationError:
        raise MarketTermsUnavailableError("market terms are out of range") from None
