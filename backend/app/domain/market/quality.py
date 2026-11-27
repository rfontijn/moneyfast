"""Minimal data-quality classification for market data."""

from datetime import datetime, timedelta
from enum import StrEnum

from app.domain.market.values import DomainModel


class DataQualityStatus(StrEnum):
    CURRENT = "current"
    STALE = "stale"
    MISSING = "missing"
    INVALID = "invalid"


class DataQuality(DomainModel):
    status: DataQualityStatus
    reason: str | None = None

    @property
    def is_usable(self) -> bool:
        return self.status is DataQualityStatus.CURRENT


def assess_freshness(
    observed_at: datetime | None, *, now: datetime, max_age: timedelta
) -> DataQuality:
    """Classify a data timestamp as current, stale, missing or invalid (future-dated)."""
    if max_age <= timedelta(0):
        raise ValueError("max_age must be positive")
    if now.utcoffset() is None or (observed_at is not None and observed_at.utcoffset() is None):
        raise ValueError("timestamps must be timezone-aware")
    if observed_at is None:
        return DataQuality(status=DataQualityStatus.MISSING, reason="No data received")
    age = now - observed_at
    if age < -max_age:
        return DataQuality(status=DataQualityStatus.INVALID, reason="Timestamp is in the future")
    if age > max_age:
        return DataQuality(status=DataQualityStatus.STALE, reason=f"Data is older than {max_age}")
    return DataQuality(status=DataQualityStatus.CURRENT)
