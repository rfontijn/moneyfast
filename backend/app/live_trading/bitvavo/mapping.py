"""Map a Bitvavo ``GET /v2/order`` response to the provider-neutral order view.

Identity is checked first: a response for another market or order is never trusted.
Amounts must be JSON strings (no floats, NaN or Infinity); timestamps are epoch milliseconds.
"""

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr

from app.live_trading.exchange import (
    ExchangeOrderRead,
    ExchangeOrderView,
    PayloadDefect,
    ReadOutcome,
)
from app.live_trading.models import ExchangeStatus, FillSource, LiveFill
from app.market_data.providers.bitvavo.messages import BitvavoDecimal

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

STATUSES: Mapping[str, ExchangeStatus] = {
    "new": ExchangeStatus.NEW,
    "awaitingTrigger": ExchangeStatus.AWAITING_TRIGGER,
    "partiallyFilled": ExchangeStatus.PARTIALLY_FILLED,
    "filled": ExchangeStatus.FILLED,
    "canceled": ExchangeStatus.CANCELED,
    "expired": ExchangeStatus.EXPIRED,
}
ORDER_TYPES: Mapping[str, str] = {
    "limit": "limit",
    "market": "market",
    "stopLoss": "stop_loss",
    "stopLossLimit": "stop_loss_limit",
    "takeProfit": "take_profit",
    "takeProfitLimit": "take_profit_limit",
}


class _Wire(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class _WireFill(_Wire):
    id: StrictStr
    timestamp: StrictInt
    amount: BitvavoDecimal
    price: BitvavoDecimal
    taker: StrictBool
    settled: StrictBool
    fee: BitvavoDecimal | None = None
    fee_currency: StrictStr | None = Field(default=None, alias="feeCurrency")


class _WireOrder(_Wire):
    side: StrictStr
    order_type: StrictStr = Field(alias="orderType")
    time_in_force: StrictStr | None = Field(default=None, alias="timeInForce")
    status: StrictStr
    amount: BitvavoDecimal
    filled_amount: BitvavoDecimal = Field(alias="filledAmount")
    amount_remaining: BitvavoDecimal = Field(alias="amountRemaining")
    fee_paid: BitvavoDecimal = Field(alias="feePaid")
    fee_currency: StrictStr | None = Field(default=None, alias="feeCurrency")
    restatement_reason: StrictStr | None = Field(default=None, alias="restatementReason")
    fills: list[Any]


def _reject_float(value: str) -> object:
    # Bitvavo encodes amounts as strings; an unquoted fractional number is never valid here.
    raise ValueError("unexpected JSON float")


def _reject_constant(value: str) -> object:
    raise ValueError("non-finite JSON number")


def decode_json(content: bytes) -> object:
    """Decode a response body, rejecting JSON floats, NaN and Infinity."""
    return json.loads(content, parse_float=_reject_float, parse_constant=_reject_constant)


def from_epoch_ms(value: int) -> datetime:
    if isinstance(value, bool) or value <= 0:
        raise ValueError("timestamp must be positive epoch milliseconds")
    return _EPOCH + timedelta(milliseconds=value)


def _invalid(defect: PayloadDefect) -> ExchangeOrderRead:
    return ExchangeOrderRead(outcome=ReadOutcome.INVALID_PAYLOAD, defect=defect)


def _uuid(value: object) -> UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


def _fill(raw: object, market: str, order_id: str) -> LiveFill:
    wire = _WireFill.model_validate(raw)
    if wire.settled and (wire.fee is None or wire.fee_currency is None):
        raise ValueError("a settled fill requires a fee and a fee currency")
    return LiveFill(
        market=market,
        exchange_order_id=order_id,
        fill_id=wire.id,
        amount=wire.amount,
        price=wire.price,
        taker=wire.taker,
        settled=wire.settled,
        # The fee of a not-yet-settled fill is provisional and is never passed on.
        fee=wire.fee if wire.settled else None,
        fee_currency=wire.fee_currency if wire.settled else None,
        source=FillSource.REST_ORDER,
        executed_at=from_epoch_ms(wire.timestamp),
    )


def map_order(
    payload: object,
    *,
    market: str,
    exchange_order_id: str | None,
    client_order_id: UUID | None,
) -> ExchangeOrderRead:
    """Map a decoded response for exactly the requested market and order identity."""
    if not isinstance(payload, dict):
        return _invalid(PayloadDefect.IDENTITY)
    order_id = payload.get("orderId")
    client_id = _uuid(payload.get("clientOrderId"))
    if (
        payload.get("market") != market
        or not isinstance(order_id, str)
        or not 1 <= len(order_id) <= 64
        or (exchange_order_id is not None and order_id != exchange_order_id)
        or (client_order_id is not None and client_id != client_order_id)
    ):
        return _invalid(PayloadDefect.IDENTITY)

    try:
        wire = _WireOrder.model_validate(payload)
        if client_id is None:
            raise ValueError("own orders always carry a UUID client order ID")
        fields: dict[str, Any] = {
            "market": market,
            "exchange_order_id": order_id,
            "client_order_id": client_id,
            "side": wire.side,
            "order_type": ORDER_TYPES[wire.order_type],
            "time_in_force": wire.time_in_force,
            "status": STATUSES[wire.status],
            "amount": wire.amount,
            "filled_amount": wire.filled_amount,
            "amount_remaining": wire.amount_remaining,
            "fee_paid": wire.fee_paid,
            "fee_currency": wire.fee_currency,
            "restatement_reason": wire.restatement_reason,
        }
        ExchangeOrderView(**fields)
    except ValueError, KeyError:
        return _invalid(PayloadDefect.ORDER)

    try:
        fills = tuple(_fill(raw, market, order_id) for raw in wire.fills)
        view = ExchangeOrderView(**fields, fills=fills)
    except ValueError:
        return _invalid(PayloadDefect.FILL)
    return ExchangeOrderRead(outcome=ReadOutcome.FOUND, order=view)
