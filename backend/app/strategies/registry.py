"""Registry of strategy configuration types per strategy identifier and version."""

from app.strategies.ema_trend_rsi import STRATEGY_ID, STRATEGY_VERSION, EmaTrendRsiConfig
from app.strategies.models import StrategyConfig

_CONFIG_TYPES: dict[tuple[str, str], type[StrategyConfig]] = {
    (STRATEGY_ID, STRATEGY_VERSION): EmaTrendRsiConfig,
}


def config_type_for(strategy_id: str, version: str) -> type[StrategyConfig]:
    """Configuration type of a strategy version; unknown combinations are rejected."""
    try:
        return _CONFIG_TYPES[(strategy_id, version)]
    except KeyError:
        raise ValueError(
            f"No configuration type is registered for strategy {strategy_id} {version}"
        ) from None
