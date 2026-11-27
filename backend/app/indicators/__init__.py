"""Provider-independent technical indicators over finalized candles.

This package exports only the pure calculation library. The database-backed read-only
service lives in ``app.indicators.service`` and is imported explicitly.
"""

from app.indicators.engine import (
    IndicatorInputError,
    IndicatorResult,
    compute_snapshots,
    validate_candles,
)
from app.indicators.models import INDICATOR_FIELDS, CandleGap, IndicatorSnapshot
from app.indicators.settings import (
    DECIMAL_PRECISION,
    DEFAULT_INDICATOR_SETTINGS,
    WARMUP_INTERVALS,
    IndicatorSettings,
    indicator_context,
)

__all__ = [
    "DECIMAL_PRECISION",
    "DEFAULT_INDICATOR_SETTINGS",
    "INDICATOR_FIELDS",
    "WARMUP_INTERVALS",
    "CandleGap",
    "IndicatorInputError",
    "IndicatorResult",
    "IndicatorSettings",
    "IndicatorSnapshot",
    "compute_snapshots",
    "indicator_context",
    "validate_candles",
]
