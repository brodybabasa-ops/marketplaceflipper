"""Injectable clocks. The engine never reads wall time except through these."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone


class ManualClock:
    def __init__(self, utc: datetime):
        if utc.tzinfo is None:
            raise ValueError("clock must be timezone-aware UTC")
        self._utc = utc.astimezone(timezone.utc)
        self._mono = 0.0

    def now_utc(self) -> datetime:
        return self._utc

    def now_mono(self) -> float:
        return self._mono

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("time only moves forward")
        self._mono += seconds
        self._utc += timedelta(seconds=seconds)


class WallClock:
    def now_utc(self) -> datetime:
        return datetime.now(timezone.utc)

    def now_mono(self) -> float:
        return time.monotonic()


class DemoClock:
    """Session clock anchored inside a regular-hours window.

    Wall time still advances it, but the anchor is synthetic and the UI must
    label it as a demo session clock rather than the exchange clock.
    """

    def __init__(self, anchor_utc: datetime):
        if anchor_utc.tzinfo is None:
            raise ValueError("anchor must be timezone-aware")
        self._anchor = anchor_utc.astimezone(timezone.utc)
        self._mono0 = time.monotonic()

    def now_utc(self) -> datetime:
        elapsed = time.monotonic() - self._mono0
        return self._anchor + timedelta(seconds=elapsed)

    def now_mono(self) -> float:
        return time.monotonic()
