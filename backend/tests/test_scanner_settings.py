import json
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.domain.market import InstrumentId, TimeFrame
from app.scanner.settings import MAX_SCANNER_TARGETS, ScannerWatchTarget


def configured(settings: Settings, **changes: Any) -> Settings:
    return Settings(**(settings.model_dump() | changes))


def target() -> ScannerWatchTarget:
    return ScannerWatchTarget(instrument_id=InstrumentId(uuid4()), source="bitvavo")


def test_scanner_is_disabled_and_has_no_invented_targets(settings: Settings) -> None:
    assert settings.market_scanner_enabled is False
    assert settings.market_scanner_targets == ()
    assert settings.market_scanner_timeframes == (TimeFrame.M1,)


def test_scanner_targets_are_parsed_from_json_and_timeframes_from_csv(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = target()
    monkeypatch.setenv(
        "MARKET_SCANNER_TARGETS",
        json.dumps([{"instrument_id": str(item.instrument_id), "source": item.source}]),
    )
    monkeypatch.setenv("MARKET_SCANNER_TIMEFRAMES", "1m")
    monkeypatch.setenv("MARKET_SCANNER_ENABLED", "true")
    values = settings.model_dump(
        exclude={"market_scanner_targets", "market_scanner_timeframes", "market_scanner_enabled"}
    )
    values["candle_aggregation_enabled"] = True

    parsed = Settings(**values)

    assert parsed.market_scanner_targets == (item,)
    assert parsed.market_scanner_timeframes == (TimeFrame.M1,)


def test_enabled_scanner_requires_targets_aggregation_and_enabled_timeframes(
    settings: Settings,
) -> None:
    with pytest.raises(ValidationError):
        configured(settings, market_scanner_enabled=True, candle_aggregation_enabled=True)
    with pytest.raises(ValidationError):
        configured(settings, market_scanner_enabled=True, market_scanner_targets=(target(),))
    with pytest.raises(ValidationError):
        configured(
            settings,
            market_scanner_enabled=True,
            market_scanner_targets=(target(),),
            market_scanner_timeframes=(TimeFrame.M1,),
            candle_aggregation_enabled=True,
            candle_timeframes=(TimeFrame.M5,),
        )


def test_watchlist_and_timeframes_are_bounded_and_unique(settings: Settings) -> None:
    targets = tuple(target() for _ in range(MAX_SCANNER_TARGETS))
    assert configured(settings, market_scanner_targets=targets).market_scanner_targets == targets

    with pytest.raises(ValidationError):
        configured(settings, market_scanner_targets=(*targets, target()))
    with pytest.raises(ValidationError):
        configured(settings, market_scanner_targets=(targets[0], targets[0]))
    with pytest.raises(ValidationError):
        configured(settings, market_scanner_timeframes=(TimeFrame.M1, TimeFrame.M1))
    with pytest.raises(ValidationError):
        configured(settings, market_scanner_timeframes=(TimeFrame.M15,))
    with pytest.raises(ValidationError):
        configured(settings, market_scanner_timeframes=(TimeFrame.M5,))
    with pytest.raises(ValidationError):
        configured(
            settings,
            market_scanner_targets=({"instrument_id": "not-a-uuid", "source": "bitvavo"},),
        )
    with pytest.raises(ValidationError):
        configured(
            settings,
            market_scanner_targets=({"instrument_id": str(uuid4()), "source": "INVALID"},),
        )


def test_scanner_candle_age_budget_is_enforced_only_when_enabled(settings: Settings) -> None:
    options = {
        "market_scanner_enabled": True,
        "market_scanner_targets": (target(),),
        "candle_aggregation_enabled": True,
        "candle_allowed_lateness_seconds": 57,
        "candle_flush_interval_seconds": 1,
    }
    accepted = configured(settings, **options)
    assert accepted.candle_timeframes == (TimeFrame.M1, TimeFrame.M5)

    with pytest.raises(ValidationError, match="candle age"):
        configured(settings, **(options | {"candle_flush_interval_seconds": 1.000001}))
    large_budget = options | {
        "candle_allowed_lateness_seconds": 300,
        "candle_flush_interval_seconds": 300,
    }
    with pytest.raises(ValidationError, match="candle age"):
        configured(settings, **large_budget)

    disabled = configured(
        settings,
        candle_aggregation_enabled=True,
        candle_allowed_lateness_seconds=300,
        candle_flush_interval_seconds=300,
    )
    assert disabled.market_scanner_enabled is False


def test_signal_persistence_is_disabled_by_default(settings: Settings) -> None:
    assert settings.signal_persistence_enabled is False


def test_signal_persistence_requires_the_scanner(settings: Settings) -> None:
    with pytest.raises(ValidationError, match="SIGNAL_PERSISTENCE_ENABLED requires"):
        configured(settings, signal_persistence_enabled=True)

    enabled = configured(
        settings,
        signal_persistence_enabled=True,
        market_scanner_enabled=True,
        market_scanner_targets=(target(),),
        candle_aggregation_enabled=True,
    )
    assert enabled.signal_persistence_enabled is True
