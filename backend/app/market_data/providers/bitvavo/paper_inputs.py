"""On-demand read-only Bitvavo quotes and authenticated market fees.

See TASK-017C for official sources, units, permissions and observation semantics.
No orders, subscriptions, cache or public-fee fallback are implemented here.
"""

import asyncio
import hashlib
import hmac
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from pydantic import SecretStr, TypeAdapter, ValidationError

from app.domain.market import FeeRateOrigin, FeeRates, Instrument, ProviderInstrumentMapping, Ticker
from app.market_data.providers.bitvavo.mapping import from_epoch_ns, to_ticker
from app.market_data.providers.bitvavo.messages import (
    BitvavoDecimal,
    BookSnapshotData,
    Ticker24hData,
)
from app.market_data.transport import (
    TransportError,
    WebSocketConnection,
    WebSocketTransport,
)
from app.paper_trading.inputs import (
    AccountFeeSnapshot,
    PaperInputsUnavailableError,
    ServerClock,
)

_DECIMAL = TypeAdapter(BitvavoDecimal)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
logger = logging.getLogger(__name__)
EXCHANGE_URL = "wss://ws.bitvavo.com/v2/"


class BitvavoPaperInputs:
    def __init__(
        self,
        *,
        transport: WebSocketTransport,
        api_key: SecretStr,
        api_secret: SecretStr,
        timeout_seconds: float,
        clock: ServerClock,
    ) -> None:
        self._transport = transport
        self._key = api_key
        self._secret = api_secret
        self._timeout = timeout_seconds
        self._clock = clock

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[WebSocketConnection]:
        connection: WebSocketConnection | None = None
        try:
            async with asyncio.timeout(self._timeout):
                connection = await self._transport.connect(EXCHANGE_URL)
                yield connection
        except (TransportError, TimeoutError):
            raise PaperInputsUnavailableError("exchange_unavailable") from None
        except (ValidationError, ValueError, OverflowError, RecursionError):
            raise PaperInputsUnavailableError("exchange_payload_invalid") from None
        finally:
            if connection is not None:
                try:
                    async with asyncio.timeout(self._timeout):
                        await connection.close()
                except (TransportError, TimeoutError):
                    logger.warning(
                        "Paper input connection close failed",
                        extra={"event": "paper.provider_close_failed", "provider": "bitvavo"},
                    )

    @staticmethod
    def _check_mapping(mapping: ProviderInstrumentMapping) -> None:
        if mapping.source != "bitvavo":
            raise PaperInputsUnavailableError("source_unavailable")

    @staticmethod
    async def _receive(
        connection: WebSocketConnection, action: str, request_id: int
    ) -> object:
        for _ in range(20):
            raw = json.loads(await connection.receive())
            if not isinstance(raw, dict):
                raise PaperInputsUnavailableError("exchange_payload_invalid")
            if "errorCode" in raw or raw.get("event") == "error":
                raise PaperInputsUnavailableError("exchange_request_failed")
            if action == "authenticate" and raw.get("event") == "authenticate":
                if raw.get("authenticated") is not True:
                    raise PaperInputsUnavailableError("exchange_authentication_failed")
                return raw
            if (
                type(raw.get("requestId")) is int
                and raw["requestId"] == request_id
                and raw.get("action") == action
                and "response" in raw
            ):
                payload: object = raw["response"]
                return payload
        raise PaperInputsUnavailableError("exchange_response_missing")

    async def get_quote(
        self, instrument: Instrument, mapping: ProviderInstrumentMapping
    ) -> Ticker:
        self._check_mapping(mapping)
        if (
            mapping.instrument_id != instrument.id
            or mapping.external_id != f"{instrument.base_asset}-{instrument.quote_asset}"
        ):
            raise PaperInputsUnavailableError("instrument_market_mismatch")
        async with self._connection() as connection:
            await connection.send(
                json.dumps(
                    {"action": "getBook", "requestId": 1, "market": mapping.external_id, "depth": 1}
                )
            )
            book = BookSnapshotData.model_validate(await self._receive(connection, "getBook", 1))
            if (
                book.market != mapping.external_id
                or not book.bids
                or not book.asks
                or book.bids[0][0] <= 0
                or book.asks[0][0] <= 0
                or book.bids[0][1] <= 0
                or book.asks[0][1] <= 0
                or book.bids[0][0] > book.asks[0][0]
                or book.timestamp <= 0
            ):
                raise PaperInputsUnavailableError("quote_unavailable")
            await connection.send(
                json.dumps(
                    {"action": "getTicker24h", "requestId": 2, "market": mapping.external_id}
                )
            )
            raw = await self._receive(connection, "getTicker24h", 2)
            if isinstance(raw, list):
                if len(raw) != 1:
                    raise PaperInputsUnavailableError("ticker_market_ambiguous")
                raw = raw[0]
            ticker = Ticker24hData.model_validate(raw)
            if ticker.market != mapping.external_id:
                raise PaperInputsUnavailableError("ticker_market_mismatch")
            normalized = to_ticker(ticker, mapping.instrument_id)
            # Last/volume are descriptive only; bid/ask retain the book's provider timestamp.
            return Ticker(
                instrument_id=mapping.instrument_id,
                source="bitvavo",
                last_price=normalized.last_price,
                volume_24h=normalized.volume_24h,
                best_bid=book.bids[0][0],
                best_ask=book.asks[0][0],
                timestamp=from_epoch_ns(book.timestamp),
            )

    async def get_account_fees(
        self, mapping: ProviderInstrumentMapping, quote_asset: str
    ) -> AccountFeeSnapshot:
        self._check_mapping(mapping)
        if not mapping.external_id.endswith(f"-{quote_asset}"):
            raise PaperInputsUnavailableError("fee_quote_asset_mismatch")
        async with self._connection() as connection:
            delta = self._clock() - _EPOCH
            milliseconds = (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000
            signature = hmac.new(
                self._secret.get_secret_value().encode("ascii"),
                f"{milliseconds}GET/v2/websocket".encode("ascii"),
                hashlib.sha256,
            ).hexdigest()
            await connection.send(
                json.dumps(
                    {
                        "action": "authenticate",
                        "key": self._key.get_secret_value(),
                        "signature": signature,
                        "timestamp": milliseconds,
                        "window": 10000,
                    }
                )
            )
            await self._receive(connection, "authenticate", 0)
            await connection.send(
                json.dumps(
                    {
                        "action": "privateGetFees",
                        "requestId": 1,
                        "market": mapping.external_id,
                        "quote": quote_asset,
                    }
                )
            )
            raw = await self._receive(connection, "privateGetFees", 1)
            observed_at = self._clock()
            if not isinstance(raw, dict):
                raise PaperInputsUnavailableError("account_fee_invalid")
            # The response doesn't echo a market: correlation is to our market-scoped request.
            for name, expected in (("market", mapping.external_id), ("quote", quote_asset)):
                if name in raw and raw[name] != expected:
                    raise PaperInputsUnavailableError("account_fee_market_mismatch")
            return AccountFeeSnapshot(
                mapping=mapping,
                rates=FeeRates(
                    source="bitvavo",
                    observed_at=observed_at,
                    origin=FeeRateOrigin.ACCOUNT,
                    maker_fee_rate=self._rate(raw, "maker"),
                    taker_fee_rate=self._rate(raw, "taker"),
                ),
            )

    @staticmethod
    def _rate(raw: dict[str, Any], name: str) -> Decimal:
        return _DECIMAL.validate_python(raw.get(name))
