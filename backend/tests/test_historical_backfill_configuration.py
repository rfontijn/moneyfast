"""Configuration guardrails for historical candle backfill."""

import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings


def settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "database_host": "localhost",
        "database_name": "unit_test",
        "database_user": "unit_test",
        "database_password": SecretStr("unit-test-not-a-real-credential"),
    }
    values.update(overrides)
    return Settings.model_validate(values)


def test_backfill_is_disabled_by_default() -> None:
    configured = settings()

    assert configured.historical_backfill_enabled is False
    assert configured.historical_backfill_max_intervals == 200_000
    assert configured.historical_backfill_settlement_seconds == 60
    assert configured.historical_backfill_request_interval_seconds == 0.25


def test_backfill_requires_admin_api_and_market_allowlist() -> None:
    with pytest.raises(
        ValidationError, match="HISTORICAL_BACKFILL_ENABLED requires ADMIN_API_ENABLED"
    ):
        settings(historical_backfill_enabled=True, bitvavo_markets=("BTC-EUR",))

    with pytest.raises(
        ValidationError, match="HISTORICAL_BACKFILL_ENABLED requires BITVAVO_MARKETS"
    ):
        settings(
            historical_backfill_enabled=True,
            admin_api_enabled=True,
            admin_api_token=SecretStr("a" * 43),
        )


def test_valid_backfill_configuration_requires_only_admin_token_and_allowlist() -> None:
    configured = settings(
        historical_backfill_enabled=True,
        admin_api_enabled=True,
        admin_api_token=SecretStr("a" * 43),
        bitvavo_markets=("BTC-EUR",),
    )

    assert configured.historical_backfill_enabled is True
    assert configured.bitvavo_enabled is False


@pytest.mark.parametrize("max_intervals", [0, 1_000_001])
def test_backfill_interval_limit_is_bounded(max_intervals: int) -> None:
    with pytest.raises(ValidationError):
        settings(historical_backfill_max_intervals=max_intervals)
