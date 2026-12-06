"""Stable runtime-control identifiers and process-local state types."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class RuntimeActualState(StrEnum):
    DISABLED = "disabled"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


COMPONENTS = (
    "market_data_stream",
    "candle_aggregation",
    "market_scanner",
    "signal_persistence",
    "paper_trading",
)
REQUIRES: dict[str, tuple[str, ...]] = {
    "market_data_stream": (),
    "candle_aggregation": ("market_data_stream",),
    "market_scanner": ("candle_aggregation",),
    "signal_persistence": ("market_scanner",),
    "paper_trading": (),
}
START_ORDER = (
    "candle_aggregation",
    "market_data_stream",
    "market_scanner",
    "signal_persistence",
    "paper_trading",
)
STOP_ORDER = tuple(reversed(START_ORDER))


@dataclass(slots=True)
class RuntimeComponentState:
    component_id: str
    allowed: bool
    desired: bool
    actual: RuntimeActualState
    version: int = 0
    updated_at: datetime | None = None
    updated_by: str | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class RuntimeComponentView:
    component_id: str
    allowed: bool
    desired: bool
    actual: RuntimeActualState
    requires: tuple[str, ...]
    required_by: tuple[str, ...]
    version: int
    updated_at: datetime | None
    updated_by: str | None
    error_code: str | None
