"""Validated environment configuration shared by the API and migrations."""

import re
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from fastapi import Request
from pydantic import (
    Field,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy import URL

from app.domain.market.timeframe import TimeFrame
from app.paper_trading.models import PaperTradingPolicy
from app.risk import RiskLimits
from app.scanner.settings import (
    MAX_CANDLE_AGE_SECONDS,
    MAX_SCANNER_TARGETS,
    SCAN_INTERVAL_SECONDS,
    SETTLEMENT_BUFFER_SECONDS,
    ScannerWatchTarget,
)

MAX_LIVE_MARKETS = 10
MarketDataChannelName = Literal["ticker", "trades", "order_book"]
_BITVAVO_MARKET = re.compile(r"^[A-Z0-9]{1,20}-[A-Z0-9]{1,20}$")
SUPPORTED_CANDLE_TIMEFRAMES = frozenset({TimeFrame.M1, TimeFrame.M5})


class ConfigurationError(RuntimeError):
    """Required application configuration is missing or invalid."""


def _split_csv(value: object) -> object:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        case_sensitive=False, hide_input_in_errors=True, str_strip_whitespace=True
    )

    app_environment: Literal["Development", "Production"] = "Development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    database_host: str = Field(min_length=1)
    database_port: int = Field(default=5432, ge=1, le=65535)
    database_name: str = Field(min_length=1)
    database_user: str = Field(min_length=1)
    database_password: SecretStr = Field(min_length=1)
    database_pool_size: int = Field(default=5, ge=1)
    database_max_overflow: int = Field(default=10, ge=0)

    # Public Bitvavo market data; no credentials are required or accepted.
    bitvavo_enabled: bool = False
    bitvavo_ws_url: str = "wss://ws.bitvavo.com/v2/"
    bitvavo_markets: Annotated[tuple[str, ...], NoDecode] = ()
    bitvavo_channels: Annotated[frozenset[MarketDataChannelName], NoDecode] = frozenset(
        {"ticker", "trades", "order_book"}
    )
    bitvavo_connect_timeout_seconds: float = Field(default=10, gt=0, le=120)
    bitvavo_subscription_timeout_seconds: float = Field(default=10, gt=0, le=120)
    bitvavo_idle_timeout_seconds: float = Field(default=60, ge=0, le=3600)
    bitvavo_reconnect_initial_delay_seconds: float = Field(default=1, ge=0.1, le=300)
    bitvavo_reconnect_max_delay_seconds: float = Field(default=60, ge=0.1, le=3600)
    bitvavo_reconnect_multiplier: float = Field(default=2, ge=1, le=10)
    bitvavo_reconnect_stable_after_seconds: float = Field(default=60, gt=0, le=3600)
    bitvavo_rate_limit_cooldown_seconds: float = Field(default=900, ge=1, le=3600)
    historical_backfill_enabled: bool = False
    historical_backfill_max_intervals: int = Field(default=200_000, ge=1, le=1_000_000)
    historical_backfill_settlement_seconds: int = Field(default=60, ge=0, le=3600)
    historical_backfill_request_interval_seconds: float = Field(default=0.25, ge=0.05, le=10)
    backtesting_enabled: bool = False
    backtesting_max_intervals: int = Field(default=200_000, ge=1, le=200_000)
    bitvavo_order_book_depth: int = Field(default=25, ge=1, le=1000)
    bitvavo_order_book_snapshot_depth: int = Field(default=1000, ge=1, le=1000)
    bitvavo_order_book_snapshot_timeout_seconds: float = Field(default=10, gt=0, le=120)
    bitvavo_order_book_resync_min_interval_seconds: float = Field(default=5, ge=0, le=600)
    bitvavo_stale_after_seconds: float = Field(default=15, gt=0, le=3600)
    bitvavo_trades_stale_after_seconds: float = Field(default=300, gt=0, le=86400)

    # Provider-independent OHLCV aggregation of public trades.
    candle_aggregation_enabled: bool = False
    candle_timeframes: Annotated[tuple[TimeFrame, ...], NoDecode] = (TimeFrame.M1, TimeFrame.M5)
    candle_allowed_lateness_seconds: float = Field(default=5, ge=0, le=300)
    candle_persistence_batch_size: int = Field(default=100, ge=1, le=1000)
    candle_flush_interval_seconds: float = Field(default=5, gt=0, le=300)

    market_scanner_enabled: bool = False
    market_scanner_targets: tuple[ScannerWatchTarget, ...] = ()
    market_scanner_timeframes: Annotated[tuple[TimeFrame, ...], NoDecode] = (TimeFrame.M1,)

    # Stores signals of current scanner targets; requires the scanner.
    signal_persistence_enabled: bool = False

    paper_trading_api_enabled: bool = False
    paper_trading_operator_token: SecretStr | None = None
    paper_trading_provider: Literal["bitvavo"] | None = None
    paper_trading_risk_limits: Annotated[RiskLimits | None, NoDecode] = None
    paper_trading_policy: Annotated[PaperTradingPolicy | None, NoDecode] = None
    paper_trading_timeout_seconds: float | None = Field(default=None, gt=0, le=30)
    paper_bitvavo_api_key: SecretStr | None = None
    paper_bitvavo_api_secret: SecretStr | None = None

    # Live operator API at /api/v1/live (TASK-025E1). Off by default. Order submission also
    # stays closed until the reviewed code gate LIVE_ORDER_SUBMISSION_VERIFIED is opened.
    live_trading_api_enabled: bool = False
    live_trading_operator_token: SecretStr | None = None
    # The human operator recorded as approver on every live approval.
    live_trading_operator_name: str | None = None
    # The fixed Bitvavo operatorId sent with every ScalpAI order (B-13).
    live_trading_operator_id: int | None = Field(default=None, ge=1, le=2**63 - 1)
    live_trading_risk_limits: Annotated[RiskLimits | None, NoDecode] = None
    live_trading_timeout_seconds: float | None = Field(default=None, gt=0, le=30)
    # The EUR markets live trading may use; the account stream and C2 watch exactly these.
    live_trading_markets: Annotated[tuple[str, ...], NoDecode] = ()
    # Bitvavo key with view and trade rights only; never withdrawal rights.
    live_bitvavo_api_key: SecretStr | None = None
    live_bitvavo_api_secret: SecretStr | None = None

    # Read-only server-to-server invalidation stream at /api/v1/events (TASK-018).
    realtime_events_enabled: bool = False
    realtime_events_token: SecretStr | None = None

    admin_api_enabled: bool = False
    admin_api_token: SecretStr | None = None

    @model_validator(mode="before")
    @classmethod
    def _empty_optional_is_unset(cls, data: object) -> object:
        """An empty optional setting, such as Compose's ``${X:-}``, counts as unset.

        Only settings without a value by default (``None``) qualify. An explicitly empty
        list setting, such as ``BITVAVO_CHANNELS=``, is still refused by its own validator,
        and an enabled feature still requires every setting it needs.
        """
        if not isinstance(data, dict):
            return data
        optional = {name for name, info in cls.model_fields.items() if info.default is None}
        return {
            key: value
            for key, value in data.items()
            if not (
                isinstance(value, str)
                and not value.strip()
                and isinstance(key, str)
                and key.lower() in optional
            )
        }

    @field_validator(
        "paper_trading_risk_limits",
        "paper_trading_policy",
        "live_trading_risk_limits",
        mode="before",
    )
    @classmethod
    def _parse_paper_models(cls, value: object, info: ValidationInfo) -> object:
        if not isinstance(value, str):
            return value
        # Both models forbid extras and require every limit; no permissive defaults.
        if info.field_name in {"paper_trading_risk_limits", "live_trading_risk_limits"}:
            return RiskLimits.model_validate_json(value)
        return PaperTradingPolicy.model_validate_json(value)

    @model_validator(mode="after")
    def _validate_paper(self) -> Self:
        if not self.paper_trading_api_enabled:
            return self
        if (
            self.paper_trading_provider is None
            or self.paper_trading_risk_limits is None
            or self.paper_trading_policy is None
            or self.paper_trading_timeout_seconds is None
        ):
            raise ValueError("Enabled paper API requires provider, risk limits, policy and timeout")
        token = self.paper_trading_operator_token
        if token is None or not re.fullmatch(r"[A-Za-z0-9_-]{43,256}", token.get_secret_value()):
            raise ValueError("Enabled paper API requires a separately generated operator token")
        for credential in (self.paper_bitvavo_api_key, self.paper_bitvavo_api_secret):
            if credential is None:
                raise ValueError(
                    "Enabled paper API requires separate read-only exchange credentials"
                )
            value = credential.get_secret_value()
            if not value.strip() or len(value) > 512 or not value.isascii():
                raise ValueError("Enabled paper API requires valid read-only exchange credentials")
            if value == token.get_secret_value():
                raise ValueError("Operator and exchange credentials must be distinct")
        return self

    @model_validator(mode="after")
    def _validate_live(self) -> Self:
        if not self.live_trading_api_enabled:
            return self
        if (
            self.live_trading_risk_limits is None
            or self.live_trading_timeout_seconds is None
            or self.live_trading_operator_id is None
            or not self.live_trading_markets
        ):
            raise ValueError(
                "Enabled live API requires risk limits, timeout, markets and a Bitvavo operatorId"
            )
        name = self.live_trading_operator_name
        if name is None or not re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", name):
            raise ValueError("Enabled live API requires the operator name")
        token = self.live_trading_operator_token
        if token is None or not re.fullmatch(r"[A-Za-z0-9_-]{43,256}", token.get_secret_value()):
            raise ValueError("Enabled live API requires a separately generated operator token")
        credentials = (self.live_bitvavo_api_key, self.live_bitvavo_api_secret)
        for credential in credentials:
            if credential is None:
                raise ValueError("Enabled live API requires separate trade-only credentials")
            value = credential.get_secret_value()
            if not value.strip() or len(value) > 512 or not value.isascii():
                raise ValueError("Enabled live API requires valid trade-only credentials")
        secrets = [
            value.get_secret_value()
            for value in (
                token,
                *credentials,
                self.paper_trading_operator_token,
                self.paper_bitvavo_api_key,
                self.paper_bitvavo_api_secret,
                self.realtime_events_token,
                self.admin_api_token,
                self.database_password,
            )
            if value is not None
        ]
        if len(set(secrets[:3])) != 3 or any(live in secrets[3:] for live in secrets[:3]):
            raise ValueError("Live credentials must differ from each other and every credential")
        return self

    @model_validator(mode="after")
    def _validate_realtime_events(self) -> Self:
        if not self.realtime_events_enabled:
            return self
        token = self.realtime_events_token
        if token is None or not re.fullmatch(r"[A-Za-z0-9_-]{43,256}", token.get_secret_value()):
            raise ValueError("Enabled realtime events require a generated stream token")
        others = (
            self.paper_trading_operator_token,
            self.paper_bitvavo_api_key,
            self.paper_bitvavo_api_secret,
            self.database_password,
        )
        if any(
            other is not None and other.get_secret_value() == token.get_secret_value()
            for other in others
        ):
            raise ValueError("The realtime events token must differ from every other credential")
        return self

    @model_validator(mode="after")
    def _validate_admin_api(self) -> Self:
        if not self.admin_api_enabled:
            return self
        token = self.admin_api_token
        if token is None or not re.fullmatch(r"[A-Za-z0-9_-]{43,256}", token.get_secret_value()):
            raise ValueError("Enabled admin API requires a separately generated admin token")
        others = (
            self.paper_trading_operator_token,
            self.realtime_events_token,
            self.paper_bitvavo_api_key,
            self.paper_bitvavo_api_secret,
        )
        if any(
            other is not None and other.get_secret_value() == token.get_secret_value()
            for other in others
        ):
            raise ValueError("The admin API token must differ from every other credential")
        return self

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+asyncpg",
            username=self.database_user,
            password=self.database_password.get_secret_value(),
            host=self.database_host,
            port=self.database_port,
            database=self.database_name,
        )

    @field_validator(
        "bitvavo_markets",
        "bitvavo_channels",
        "candle_timeframes",
        "market_scanner_timeframes",
        "live_trading_markets",
        mode="before",
    )
    @classmethod
    def _parse_csv(cls, value: object) -> object:
        return _split_csv(value)

    @field_validator("candle_timeframes")
    @classmethod
    def _validate_timeframes(cls, value: tuple[TimeFrame, ...]) -> tuple[TimeFrame, ...]:
        if not value:
            raise ValueError("at least one timeframe is required")
        if any(timeframe not in SUPPORTED_CANDLE_TIMEFRAMES for timeframe in value):
            raise ValueError("only 1m and 5m candles are supported")
        return tuple(sorted(set(value), key=lambda timeframe: timeframe.duration))

    @field_validator("bitvavo_markets")
    @classmethod
    def _validate_markets(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(dict.fromkeys(market.upper() for market in value))
        if any(not _BITVAVO_MARKET.fullmatch(market) for market in normalized):
            raise ValueError("markets must look like BASE-QUOTE, for example BTC-EUR")
        return normalized

    @field_validator("live_trading_markets")
    @classmethod
    def _validate_live_markets(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(dict.fromkeys(market.upper() for market in value))
        if len(normalized) > MAX_LIVE_MARKETS or any(
            not re.fullmatch(r"[A-Z0-9]{1,20}-EUR", market) for market in normalized
        ):
            raise ValueError(f"at most {MAX_LIVE_MARKETS} EUR markets, for example BTC-EUR")
        return normalized

    @field_validator("market_scanner_targets")
    @classmethod
    def _validate_scanner_targets(
        cls, value: tuple[ScannerWatchTarget, ...]
    ) -> tuple[ScannerWatchTarget, ...]:
        if len(value) > MAX_SCANNER_TARGETS:
            raise ValueError(f"at most {MAX_SCANNER_TARGETS} scanner targets are allowed")
        if len({(target.instrument_id, target.source) for target in value}) != len(value):
            raise ValueError("scanner instrument and source pairs must be unique")
        return value

    @field_validator("market_scanner_timeframes")
    @classmethod
    def _validate_scanner_timeframes(cls, value: tuple[TimeFrame, ...]) -> tuple[TimeFrame, ...]:
        if value != (TimeFrame.M1,):
            raise ValueError("scanner timeframes must contain only 1m")
        return value

    @field_validator("bitvavo_ws_url")
    @classmethod
    def _validate_ws_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in {"wss", "ws"} or not parts.hostname:
            raise ValueError("must be a ws:// or wss:// URL")
        if parts.username or parts.password:
            raise ValueError("must not contain credentials")
        return value

    @model_validator(mode="after")
    def _validate_bitvavo(self) -> Self:
        if self.backtesting_enabled and not self.admin_api_enabled:
            raise ValueError("BACKTESTING_ENABLED requires ADMIN_API_ENABLED")
        if self.backtesting_enabled and not self.bitvavo_markets:
            raise ValueError("BACKTESTING_ENABLED requires BITVAVO_MARKETS")
        if self.historical_backfill_enabled and not self.admin_api_enabled:
            raise ValueError("HISTORICAL_BACKFILL_ENABLED requires ADMIN_API_ENABLED")
        if self.historical_backfill_enabled and not self.bitvavo_markets:
            raise ValueError("HISTORICAL_BACKFILL_ENABLED requires BITVAVO_MARKETS")
        if self.bitvavo_enabled and not self.bitvavo_markets:
            raise ValueError("BITVAVO_MARKETS is required when BITVAVO_ENABLED is true")
        if not self.bitvavo_channels:
            raise ValueError("BITVAVO_CHANNELS must contain at least one channel")
        if self.bitvavo_order_book_snapshot_depth < self.bitvavo_order_book_depth:
            raise ValueError("BITVAVO_ORDER_BOOK_SNAPSHOT_DEPTH must be >= ORDER_BOOK_DEPTH")
        if self.bitvavo_reconnect_max_delay_seconds < self.bitvavo_reconnect_initial_delay_seconds:
            raise ValueError("BITVAVO_RECONNECT_MAX_DELAY_SECONDS must be >= the initial delay")
        if (
            self.candle_aggregation_enabled
            and self.bitvavo_enabled
            and "trades" not in self.bitvavo_channels
        ):
            raise ValueError("CANDLE_AGGREGATION_ENABLED requires the Bitvavo trades channel")
        if self.market_scanner_enabled:
            if not self.market_scanner_targets:
                raise ValueError("MARKET_SCANNER_TARGETS is required when the scanner is enabled")
            if not self.candle_aggregation_enabled:
                raise ValueError("The scanner requires CANDLE_AGGREGATION_ENABLED")
            if not set(self.market_scanner_timeframes).issubset(self.candle_timeframes):
                raise ValueError("Scanner timeframes must be enabled for candle aggregation")
            if (
                self.candle_allowed_lateness_seconds
                + self.candle_flush_interval_seconds
                + SETTLEMENT_BUFFER_SECONDS
                + SCAN_INTERVAL_SECONDS
                > MAX_CANDLE_AGE_SECONDS
            ):
                raise ValueError("Scanner settlement and candle age may not exceed 120 seconds")
        return self

    @model_validator(mode="after")
    def _validate_signal_persistence(self) -> Self:
        if self.signal_persistence_enabled and not self.market_scanner_enabled:
            raise ValueError("SIGNAL_PERSISTENCE_ENABLED requires MARKET_SCANNER_ENABLED")
        return self


def load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        # Messages are static validator texts; inputs are never included.
        fields = sorted(
            ".".join(str(part) for part in error["loc"]).upper() or error["msg"]
            for error in exc.errors(include_input=False)
        )
        raise ConfigurationError(
            "Invalid application configuration: " + ", ".join(fields)
        ) from None


def get_settings(request: Request) -> Settings:
    settings = getattr(request.app.state, "settings", None)
    if not isinstance(settings, Settings):
        raise RuntimeError("Application settings have not been initialized")
    return settings
