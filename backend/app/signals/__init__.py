"""Pure signal engine: LONG signals with reference levels; never orders or risk validation.

This package exports only the pure domain code. ``app.signals.latest`` combines it with
scanner results and is imported explicitly.
"""

from app.signals.engine import (
    SIGNAL_DECIMAL_PLACES,
    SIGNAL_DECIMAL_PRECISION,
    SignalEngine,
    compute_score_components,
    compute_technical_score,
    signal_context,
)
from app.signals.models import (
    SUPPORTING_INDICATORS,
    ScoreComponents,
    Signal,
    SignalConfig,
    SignalOutcome,
    SignalStatus,
)

__all__ = [
    "SIGNAL_DECIMAL_PLACES",
    "SIGNAL_DECIMAL_PRECISION",
    "SUPPORTING_INDICATORS",
    "ScoreComponents",
    "Signal",
    "SignalConfig",
    "SignalEngine",
    "SignalOutcome",
    "SignalStatus",
    "compute_score_components",
    "compute_technical_score",
    "signal_context",
]
