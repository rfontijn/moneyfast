"""Configuration boundary tests for backtest jobs."""

from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings

TOKEN = "backtesting-admin-token-" + "x" * 43


def settings(**values: Any) -> Settings:
    return Settings(
        app_environment="Development",
        log_level="INFO",
        database_host="localhost",
        database_name="unit_test",
        database_user="unit_test",
        database_password=SecretStr("not-a-real-password"),
        **values,
    )


def test_backtesting_defaults_to_disabled_and_has_a_bounded_range() -> None:
    configuration = settings()

    assert configuration.backtesting_enabled is False
    assert configuration.backtesting_max_intervals == 200_000


@pytest.mark.parametrize("maximum", [0, 200_001])
def test_backtesting_max_intervals_rejects_values_outside_the_hard_bounds(
    maximum: int,
) -> None:
    with pytest.raises(ValidationError):
        settings(backtesting_max_intervals=maximum)


def test_enabling_backtesting_requires_admin_without_exposing_credentials() -> None:
    with pytest.raises(ValidationError) as error:
        settings(
            backtesting_enabled=True,
            admin_api_enabled=False,
            admin_api_token=SecretStr(TOKEN),
            bitvavo_markets=("BTC-EUR",),
        )

    assert "BACKTESTING_ENABLED requires ADMIN_API_ENABLED" in str(error.value)
    assert TOKEN not in str(error.value)


def test_enabling_backtesting_requires_a_market_allowlist() -> None:
    with pytest.raises(ValidationError, match="BACKTESTING_ENABLED requires BITVAVO_MARKETS"):
        settings(
            backtesting_enabled=True,
            admin_api_enabled=True,
            admin_api_token=SecretStr(TOKEN),
        )


def test_backtesting_needs_no_exchange_credentials() -> None:
    configuration = settings(
        backtesting_enabled=True,
        backtesting_max_intervals=1,
        admin_api_enabled=True,
        admin_api_token=SecretStr(TOKEN),
        bitvavo_markets=("BTC-EUR",),
    )

    assert configuration.backtesting_enabled is True
    assert configuration.paper_bitvavo_api_key is None
    assert configuration.paper_bitvavo_api_secret is None
