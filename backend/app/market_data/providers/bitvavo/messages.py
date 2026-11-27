"""Typed parsing of Bitvavo public WebSocket messages.

These models mirror Bitvavo's wire format and must never leave the Bitvavo
package; the adapter maps them to generic domain models. Observed live
behaviour that differs from the published docs is handled explicitly:

* ``ticker24h`` delivers ``data`` as an array (the docs show an object).
* Errors arrive as ``{"action": ..., "errorCode": ..}`` as well as
  ``{"event": "error", ...}``, sometimes without any action.
"""

import json
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, StrictInt, StrictStr, ValidationError

_DECIMAL = re.compile(r"^-?\d{1,40}(\.\d{1,40})?$")
_MAX_ERROR_TEXT = 200


class BitvavoMessageError(ValueError):
    """A message could not be parsed; ``reason`` is safe to log (no payload).

    ``event`` and ``market`` are set when the message was a JSON object whose
    event type (and market) could still be read, so a lost trade message can
    be attributed. Both are ``None`` for malformed JSON.
    """

    def __init__(self, reason: str, *, event: str | None = None, market: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.event = event
        self.market = market


def _parse_decimal(value: object) -> Decimal:
    # Numbers must be JSON strings: converting from float would lose precision.
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
        raise ValueError("expected a decimal number encoded as a string")
    return Decimal(value)


BitvavoDecimal = Annotated[Decimal, BeforeValidator(_parse_decimal)]
PriceLevel = tuple[BitvavoDecimal, BitvavoDecimal]


class _Wire(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class Ticker24hData(_Wire):
    market: StrictStr
    timestamp: StrictInt
    open: BitvavoDecimal | None = None
    high: BitvavoDecimal | None = None
    low: BitvavoDecimal | None = None
    last: BitvavoDecimal | None = None
    volume: BitvavoDecimal | None = None
    volumeQuote: BitvavoDecimal | None = None  # noqa: N815 - wire field name
    bid: BitvavoDecimal | None = None
    bidSize: BitvavoDecimal | None = None  # noqa: N815
    ask: BitvavoDecimal | None = None
    askSize: BitvavoDecimal | None = None  # noqa: N815


class Ticker24hMessage(_Wire):
    data: tuple[Ticker24hData, ...]


class TradeMessage(_Wire):
    market: StrictStr
    id: StrictStr
    price: BitvavoDecimal
    amount: BitvavoDecimal
    timestamp: StrictInt
    timestampNs: StrictInt | None = None  # noqa: N815
    side: Literal["buy", "sell"] | None = None


class BookUpdateMessage(_Wire):
    market: StrictStr
    nonce: StrictInt
    timestamp: StrictInt
    bids: tuple[PriceLevel, ...]
    asks: tuple[PriceLevel, ...]


class BookSnapshotData(_Wire):
    market: StrictStr
    nonce: StrictInt
    timestamp: StrictInt
    bids: tuple[PriceLevel, ...]
    asks: tuple[PriceLevel, ...]


class BookSnapshotMessage(_Wire):
    requestId: StrictInt  # noqa: N815
    response: BookSnapshotData


class SubscribedMessage(_Wire):
    event: StrictStr | None = None
    subscriptions: dict[StrictStr, tuple[StrictStr, ...]]


@dataclass(frozen=True, slots=True)
class ErrorMessage:
    code: int
    text: str
    action: str | None
    market: str | None
    request_id: int | None


@dataclass(frozen=True, slots=True)
class UnknownMessage:
    kind: str


BitvavoMessage = (
    Ticker24hMessage
    | TradeMessage
    | BookUpdateMessage
    | BookSnapshotMessage
    | SubscribedMessage
    | ErrorMessage
    | UnknownMessage
)


def _short(value: object) -> str | None:
    return value[:64] if isinstance(value, str) else None


def _parse_error(raw: dict[str, Any]) -> ErrorMessage:
    code = raw.get("errorCode")
    if not isinstance(code, int) or isinstance(code, bool):
        raise BitvavoMessageError("error message has an invalid errorCode", event="error")
    text = raw.get("error")
    request_id = raw.get("requestId")
    return ErrorMessage(
        code=code,
        text=text[:_MAX_ERROR_TEXT] if isinstance(text, str) else "",
        action=_short(raw.get("action")),
        market=_short(raw.get("market")),
        request_id=request_id
        if isinstance(request_id, int) and not isinstance(request_id, bool)
        else None,
    )


def _validate[M: _Wire](model: type[M], raw: dict[str, Any]) -> M:
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        # Report only field locations; never the offending input values.
        fields = sorted({".".join(str(p) for p in e["loc"]) for e in exc.errors()})
        event = raw.get("event")
        raise BitvavoMessageError(
            f"invalid {model.__name__}: " + ", ".join(fields)[:_MAX_ERROR_TEXT],
            event=_short(event) or "unknown",
            market=_short(raw.get("market")),
        ) from None


def parse_message(text: str) -> BitvavoMessage:
    try:
        # parse_float=Decimal keeps any unexpected JSON number exact; the
        # validators still reject non-string prices.
        raw = json.loads(text, parse_float=Decimal)
    except (json.JSONDecodeError, RecursionError):
        raise BitvavoMessageError("malformed JSON") from None
    if not isinstance(raw, dict):
        raise BitvavoMessageError("message is not a JSON object")

    if "errorCode" in raw:
        return _parse_error(raw)
    event = raw.get("event")
    action = raw.get("action")
    if event == "ticker24h":
        data = raw.get("data")
        if isinstance(data, dict):
            raw = {**raw, "data": [data]}
        return _validate(Ticker24hMessage, raw)
    if event == "trade":
        return _validate(TradeMessage, raw)
    if event == "book" and "nonce" in raw:
        return _validate(BookUpdateMessage, raw)
    if "subscriptions" in raw:
        # The docs show book confirmations as event "book"; live it is "subscribed".
        return _validate(SubscribedMessage, raw)
    if action == "getBook" and "response" in raw:
        return _validate(BookSnapshotMessage, raw)
    if event == "error":
        raise BitvavoMessageError("error event without errorCode", event="error")
    kind = event if isinstance(event, str) else action if isinstance(action, str) else "unknown"
    return UnknownMessage(kind=kind[:64])
