"""Deterministic synthetic SPY book. Every snapshot is labeled SYNTHETIC."""

from __future__ import annotations

from datetime import datetime, timedelta

from app.models import MarketSnapshot
from app.synthetic import EXAMPLE_EXPIRATION, leg, snapshot, underlying


class DemoFeed:
    def __init__(self) -> None:
        self.generation = 0

    def build(self, when: datetime) -> MarketSnapshot:
        self.generation += 1
        phase = self.generation % 11
        # Base book clears fees + $5 gross at the recorded ask.
        # Phase 7 trades the ask through a resting 0.40 bid. Phase 9 lifts the bid through 0.50.
        if phase == 7:
            long_ba = (120, 124)
            short_ba = (84, 84)
        elif phase == 9:
            long_ba = (180, 190)
            short_ba = (80, 90)
        else:
            long_ba = (120, 130)
            short_ba = (80, 81)
        fresh = [
            leg(
                instrument_id="SYN-L",
                strike_ticks=50_000,
                right="call",
                bid_ticks=long_ba[0],
                ask_ticks=long_ba[1],
                when=when,
            ),
            leg(
                instrument_id="SYN-S",
                strike_ticks=50_100,
                right="call",
                bid_ticks=short_ba[0],
                ask_ticks=short_ba[1],
                when=when,
            ),
            leg(
                instrument_id="SYN-PL",
                strike_ticks=50_100,
                right="put",
                bid_ticks=140,
                ask_ticks=155,
                when=when,
            ),
            leg(
                instrument_id="SYN-PS",
                strike_ticks=50_000,
                right="put",
                bid_ticks=60,
                ask_ticks=64,
                when=when,
            ),
            leg(
                instrument_id="SYN-NARROW-L",
                strike_ticks=49_800,
                right="call",
                bid_ticks=110,
                ask_ticks=113,
                when=when,
            ),
            leg(
                instrument_id="SYN-NARROW-S",
                strike_ticks=49_900,
                right="call",
                bid_ticks=70,
                ask_ticks=72,
                when=when,
            ),
            leg(
                instrument_id="SYN-W4",
                strike_ticks=49_600,
                right="call",
                bid_ticks=200,
                ask_ticks=215,
                when=when,
            ),
            leg(
                instrument_id="SYN-STALE-L",
                strike_ticks=50_200,
                right="call",
                bid_ticks=80,
                ask_ticks=84,
                when=when,
                source_time=when - timedelta(seconds=5),
            ),
            leg(
                instrument_id="SYN-STALE-S",
                strike_ticks=50_500,
                right="call",
                bid_ticks=40,
                ask_ticks=44,
                when=when,
                source_time=when - timedelta(seconds=5),
            ),
            leg(
                instrument_id="SYN-X-L",
                strike_ticks=50_300,
                right="call",
                bid_ticks=200,
                ask_ticks=100,
                when=when,
            ),
            leg(
                instrument_id="SYN-X-S",
                strike_ticks=50_400,
                right="call",
                bid_ticks=90,
                ask_ticks=94,
                when=when,
            ),
        ]
        return snapshot(
            generation=self.generation,
            when=when,
            legs=fresh,
            source="demo",
            label="SYNTHETIC",
            under=underlying(when),
        )


def anchor_utc() -> datetime:
    """14:55 America/New_York on a regular Tuesday, expressed in UTC (EST)."""
    from datetime import timezone

    # 2026-12-08 is a Tuesday and not a holiday. 19:55 UTC is 14:55 ET.
    _ = EXAMPLE_EXPIRATION
    return datetime(2026, 12, 8, 19, 55, tzinfo=timezone.utc)
