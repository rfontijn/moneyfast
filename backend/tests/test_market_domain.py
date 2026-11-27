from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.domain.market import (
    DataQualityStatus,
    Instrument,
    InstrumentId,
    MarketTrade,
    MarketType,
    OHLCVCandle,
    OrderBook,
    OrderBookLevel,
    ProviderInstrumentMapping,
    Ticker,
    TimeFrame,
    TradeSide,
    assess_freshness,
)

INSTRUMENT_ID = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
OPEN_TIME = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
CET = timezone(timedelta(hours=1))


def make_candle(**overrides: Any) -> OHLCVCandle:
    values: dict[str, Any] = {
        "instrument_id": INSTRUMENT_ID,
        "timeframe": TimeFrame.M5,
        "open_time": OPEN_TIME,
        "close_time": OPEN_TIME + timedelta(minutes=5),
        "open": Decimal("100.10"),
        "high": Decimal("101.00"),
        "low": Decimal("99.50"),
        "close": Decimal("100.80"),
        "volume": Decimal("12.345"),
        "is_final": True,
        "source": "test-source",
    }
    values.update(overrides)
    return OHLCVCandle(**values)


def make_ticker(**overrides: Any) -> Ticker:
    values: dict[str, Any] = {
        "instrument_id": INSTRUMENT_ID,
        "last_price": Decimal("100.5"),
        "best_bid": Decimal("100.4"),
        "best_ask": Decimal("100.6"),
        "volume_24h": Decimal("1500"),
        "price_change_24h": Decimal("-2.5"),
        "timestamp": OPEN_TIME,
        "source": "test-source",
    }
    values.update(overrides)
    return Ticker(**values)


def level(price: str, quantity: str) -> OrderBookLevel:
    return OrderBookLevel(price=Decimal(price), quantity=Decimal(quantity))


def make_book(**overrides: Any) -> OrderBook:
    values: dict[str, Any] = {
        "instrument_id": INSTRUMENT_ID,
        "timestamp": OPEN_TIME,
        "bids": (level("100.4", "1.5"), level("100.3", "2")),
        "asks": (level("100.6", "0.5"), level("100.7", "3")),
        "source": "test-source",
    }
    values.update(overrides)
    return OrderBook(**values)


def make_trade(**overrides: Any) -> MarketTrade:
    values: dict[str, Any] = {
        "instrument_id": INSTRUMENT_ID,
        "trade_id": "trade-1",
        "price": Decimal("100.5"),
        "quantity": Decimal("0.25"),
        "timestamp": OPEN_TIME,
        "side": TradeSide.BUY,
        "source": "test-source",
    }
    values.update(overrides)
    return MarketTrade(**values)


class TestTimeFrame:
    @pytest.mark.parametrize(
        ("value", "duration"),
        [
            ("1m", timedelta(minutes=1)),
            ("5m", timedelta(minutes=5)),
            ("15m", timedelta(minutes=15)),
            ("30m", timedelta(minutes=30)),
            ("1h", timedelta(hours=1)),
            ("4h", timedelta(hours=4)),
            ("1d", timedelta(days=1)),
        ],
    )
    def test_conversions(self, value: str, duration: timedelta) -> None:
        timeframe = TimeFrame(value)
        assert timeframe.duration == duration
        assert timeframe.seconds == int(duration.total_seconds())
        assert TimeFrame.from_duration(duration) is timeframe
        assert str(timeframe) == value

    @pytest.mark.parametrize("value", ["2h", "1M", "60", ""])
    def test_rejects_unsupported_values(self, value: str) -> None:
        with pytest.raises(ValueError):
            TimeFrame(value)

    def test_rejects_unsupported_duration(self) -> None:
        with pytest.raises(ValueError, match="Unsupported timeframe duration"):
            TimeFrame.from_duration(timedelta(hours=2))

    def test_interval_start_floors_to_utc_boundaries(self) -> None:
        timestamp = datetime(2026, 1, 5, 11, 37, 42, 123, tzinfo=CET)  # 10:37:42 UTC
        assert TimeFrame.M15.interval_start(timestamp) == datetime(2026, 1, 5, 10, 30, tzinfo=UTC)
        assert TimeFrame.H4.interval_start(timestamp) == datetime(2026, 1, 5, 8, tzinfo=UTC)
        assert TimeFrame.D1.interval_start(timestamp) == datetime(2026, 1, 5, tzinfo=UTC)
        assert TimeFrame.H1.interval_end(OPEN_TIME) == OPEN_TIME + timedelta(hours=1)

    def test_interval_start_rejects_naive_timestamps(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            TimeFrame.M1.interval_start(datetime(2026, 1, 5, 10, 0))


class TestInstrument:
    def test_valid_instrument_has_stable_generated_id(self) -> None:
        instrument = Instrument(
            symbol="BTC-EUR",
            base_asset="BTC",
            quote_asset="EUR",
            market_type=MarketType.CRYPTO_SPOT,
        )
        assert isinstance(instrument.id, UUID)
        assert instrument.is_active
        assert instrument.model_copy(update={"is_active": False}).id == instrument.id

    def test_stock_instrument(self) -> None:
        instrument = Instrument(
            symbol="AAPL", base_asset="AAPL", quote_asset="USD", market_type=MarketType.STOCK
        )
        assert instrument.market_type is MarketType.STOCK

    @pytest.mark.parametrize(
        "overrides",
        [
            {"base_asset": "EUR"},
            {"symbol": "btc-eur"},
            {"base_asset": ""},
            {"market_type": "crypto_spot"},
            {"market_type": "futures"},
        ],
    )
    def test_rejects_invalid_instrument(self, overrides: dict[str, Any]) -> None:
        values: dict[str, Any] = {
            "symbol": "BTC-EUR",
            "base_asset": "BTC",
            "quote_asset": "EUR",
            "market_type": MarketType.CRYPTO_SPOT,
        }
        with pytest.raises(ValidationError):
            Instrument(**(values | overrides))

    def test_provider_mapping_is_separate_from_identity(self) -> None:
        mapping = ProviderInstrumentMapping(
            instrument_id=INSTRUMENT_ID, source="bitvavo", external_id="BTC-EUR"
        )
        assert mapping.instrument_id == INSTRUMENT_ID
        assert "source" not in Instrument.model_fields
        with pytest.raises(ValidationError):
            ProviderInstrumentMapping(
                instrument_id=INSTRUMENT_ID, source="Bit Vavo", external_id="BTC-EUR"
            )

    def test_models_are_immutable(self) -> None:
        instrument = Instrument(
            symbol="BTC-EUR", base_asset="BTC", quote_asset="EUR", market_type=MarketType.STOCK
        )
        with pytest.raises(ValidationError):
            instrument.symbol = "ETH-EUR"  # type: ignore[misc]


class TestCandle:
    def test_valid_candle(self) -> None:
        candle = make_candle()
        assert candle.close_time - candle.open_time == TimeFrame.M5.duration
        assert candle.open == Decimal("100.10")

    @pytest.mark.parametrize(
        "overrides",
        [
            {f: Decimal("100") for f in ("open", "high", "low", "close")},
            {"open": Decimal("101.00"), "low": Decimal("100.80")},
            {"volume": Decimal("0")},
            {"is_final": False},
        ],
    )
    def test_boundary_candles_are_valid(self, overrides: dict[str, Any]) -> None:
        make_candle(**overrides)

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ({"high": Decimal("100.50")}, "high must be greater than or equal to open and close"),
            ({"low": Decimal("100.20")}, "low must be less than or equal to open and close"),
            (
                {"high": Decimal("99"), "low": Decimal("100"), "open": Decimal("99.5")},
                "high must be greater than or equal to low",
            ),
            ({"volume": Decimal("-0.001")}, "greater than or equal to 0"),
            ({"low": Decimal("0")}, "greater than 0"),
            ({"open": Decimal("-1")}, "greater than 0"),
            ({"close": Decimal("NaN")}, "finite"),
            ({"close_time": OPEN_TIME + timedelta(minutes=1)}, "timeframe duration"),
            (
                {
                    "open_time": OPEN_TIME + timedelta(seconds=30),
                    "close_time": OPEN_TIME + timedelta(minutes=5, seconds=30),
                },
                "whole minute",
            ),
            ({"timeframe": "5m"}, "instance of TimeFrame"),
            ({"open": 100.1}, "instance of Decimal"),
            ({"volume": 12}, "instance of Decimal"),
            ({"source": "Test Source"}, "pattern"),
        ],
    )
    def test_invalid_candles(self, overrides: dict[str, Any], message: str) -> None:
        with pytest.raises(ValidationError, match=message):
            make_candle(**overrides)

    def test_missing_fields_are_rejected(self) -> None:
        with pytest.raises(ValidationError, match="Field required"):
            OHLCVCandle(instrument_id=INSTRUMENT_ID)  # type: ignore[call-arg]

    def test_normalizes_timestamps_to_utc(self) -> None:
        candle = make_candle(
            open_time=datetime(2026, 1, 5, 11, 0, tzinfo=CET),
            close_time=datetime(2026, 1, 5, 11, 5, tzinfo=CET),
        )
        assert candle.open_time == OPEN_TIME
        assert candle.open_time.tzinfo is UTC
        assert candle.close_time.tzinfo is UTC

    def test_rejects_naive_timestamps(self) -> None:
        with pytest.raises(ValidationError, match="timezone"):
            make_candle(open_time=datetime(2026, 1, 5, 10, 0))

    def test_preserves_decimal_precision(self) -> None:
        price = Decimal("0.000000000000000001")
        volume = Decimal("12345678901234567890.123456789012345678")
        candle = make_candle(open=price, high=price, low=price, close=price, volume=volume)
        assert candle.open == price
        assert str(candle.volume) == "12345678901234567890.123456789012345678"


class TestTicker:
    def test_valid_ticker(self) -> None:
        ticker = make_ticker(timestamp=datetime(2026, 1, 5, 11, 0, tzinfo=CET))
        assert ticker.timestamp == OPEN_TIME
        assert ticker.price_change_24h == Decimal("-2.5")

    def test_optional_market_fields(self) -> None:
        ticker = make_ticker(best_bid=None, best_ask=None, price_change_24h=None)
        assert ticker.best_bid is None

    def test_locked_quotes_are_valid(self) -> None:
        make_ticker(best_bid=Decimal("100.5"), best_ask=Decimal("100.5"))

    @pytest.mark.parametrize(
        "overrides",
        [
            {"last_price": Decimal("0")},
            {"best_bid": Decimal("-1")},
            {"volume_24h": Decimal("-1")},
            {"best_bid": Decimal("100.7")},
            {"last_price": 100.5},
            {"price_change_24h": Decimal("Infinity")},
            {"timestamp": datetime(2026, 1, 5, 10, 0)},
        ],
    )
    def test_invalid_tickers(self, overrides: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            make_ticker(**overrides)


class TestOrderBook:
    def test_valid_order_book(self) -> None:
        book = make_book()
        assert book.best_bid == level("100.4", "1.5")
        assert book.best_ask == level("100.6", "0.5")

    def test_empty_side_and_zero_quantity_are_valid(self) -> None:
        book = make_book(bids=(), asks=(level("100.6", "0"),))
        assert book.best_bid is None

    @pytest.mark.parametrize(
        ("factory", "message"),
        [
            (lambda: level("0", "1"), "greater than 0"),
            (lambda: level("-1", "1"), "greater than 0"),
            (lambda: level("1", "-0.1"), "greater than or equal to 0"),
            (lambda: make_book(bids=(level("100.3", "1"), level("100.4", "1"))), "descending"),
            (lambda: make_book(asks=(level("100.6", "1"), level("100.6", "1"))), "ascending"),
            (lambda: make_book(bids=(level("100.7", "1"),)), "best bid must not exceed"),
            (lambda: make_book(bids=[level("100.4", "1")]), "tuple"),
        ],
    )
    def test_invalid_order_books(self, factory: Callable[[], object], message: str) -> None:
        with pytest.raises(ValidationError, match=message):
            factory()


class TestMarketTrade:
    def test_valid_trade(self) -> None:
        trade = make_trade(timestamp=datetime(2026, 1, 5, 11, 0, tzinfo=CET))
        assert trade.timestamp == OPEN_TIME
        assert trade.side is TradeSide.BUY

    def test_optional_identifier_and_side(self) -> None:
        trade = make_trade(trade_id=None, side=None)
        assert trade.trade_id is None and trade.side is None

    @pytest.mark.parametrize(
        "overrides",
        [
            {"price": Decimal("0")},
            {"quantity": Decimal("0")},
            {"quantity": Decimal("-1")},
            {"price": 1.5},
            {"side": "buy"},
            {"trade_id": ""},
            {"timestamp": datetime(2026, 1, 5, 10, 0)},
        ],
    )
    def test_invalid_trades(self, overrides: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            make_trade(**overrides)


class TestDataQuality:
    MAX_AGE = timedelta(seconds=30)

    @pytest.mark.parametrize(
        ("observed_at", "status"),
        [
            (OPEN_TIME - timedelta(seconds=30), DataQualityStatus.CURRENT),
            (OPEN_TIME - timedelta(seconds=31), DataQualityStatus.STALE),
            (None, DataQualityStatus.MISSING),
            (OPEN_TIME + timedelta(seconds=31), DataQualityStatus.INVALID),
            (OPEN_TIME + timedelta(seconds=5), DataQualityStatus.CURRENT),
        ],
    )
    def test_assess_freshness(self, observed_at: datetime | None, status: str) -> None:
        quality = assess_freshness(observed_at, now=OPEN_TIME, max_age=self.MAX_AGE)
        assert quality.status is status
        assert quality.is_usable is (status is DataQualityStatus.CURRENT)

    def test_rejects_invalid_arguments(self) -> None:
        with pytest.raises(ValueError, match="positive"):
            assess_freshness(OPEN_TIME, now=OPEN_TIME, max_age=timedelta(0))
        with pytest.raises(ValueError, match="timezone-aware"):
            assess_freshness(datetime(2026, 1, 5), now=OPEN_TIME, max_age=self.MAX_AGE)
