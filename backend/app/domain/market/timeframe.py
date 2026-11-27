"""Candle timeframes."""

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Self

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class TimeFrame(StrEnum):
    M1 = "1m"
    M5 = "5m"
    M15 = "15m"
    M30 = "30m"
    H1 = "1h"
    H4 = "4h"
    D1 = "1d"

    @property
    def duration(self) -> timedelta:
        return _DURATIONS[self]

    @property
    def seconds(self) -> int:
        return int(self.duration.total_seconds())

    @classmethod
    def from_duration(cls, duration: timedelta) -> Self:
        for timeframe in cls:
            if timeframe.duration == duration:
                return timeframe
        raise ValueError(f"Unsupported timeframe duration: {duration}")

    def interval_start(self, timestamp: datetime) -> datetime:
        """Floor a timestamp to its UTC-epoch-aligned interval start.

        Exchange-session-aligned markets, such as stocks, may use other boundaries.
        """
        if timestamp.utcoffset() is None:
            raise ValueError("timestamp must be timezone-aware")
        utc = timestamp.astimezone(UTC)
        return utc - (utc - _EPOCH) % self.duration

    def interval_end(self, open_time: datetime) -> datetime:
        """Exclusive end of the interval that starts at ``open_time``."""
        return open_time + self.duration


_DURATIONS: dict[TimeFrame, timedelta] = {
    TimeFrame.M1: timedelta(minutes=1),
    TimeFrame.M5: timedelta(minutes=5),
    TimeFrame.M15: timedelta(minutes=15),
    TimeFrame.M30: timedelta(minutes=30),
    TimeFrame.H1: timedelta(hours=1),
    TimeFrame.H4: timedelta(hours=4),
    TimeFrame.D1: timedelta(days=1),
}
