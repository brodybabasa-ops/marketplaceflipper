"""Regular-hours session clock for America/New_York.

The holiday list is maintained in-repo for 2025–2027. It is not a live
exchange calendar feed. Early closes are 13:00 ET.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.config import StrategyConfig

ET = ZoneInfo("America/New_York")

# Full closures. Observed dates are used when the holiday falls on a weekend.
HOLIDAYS: frozenset[date] = frozenset(
    {
        # 2025
        date(2025, 1, 1),
        date(2025, 1, 9),  # National Day of Mourning
        date(2025, 1, 20),
        date(2025, 2, 17),
        date(2025, 4, 18),
        date(2025, 5, 26),
        date(2025, 6, 19),
        date(2025, 7, 4),
        date(2025, 9, 1),
        date(2025, 11, 27),
        date(2025, 12, 25),
        # 2026
        date(2026, 1, 1),
        date(2026, 1, 19),
        date(2026, 2, 16),
        date(2026, 4, 3),
        date(2026, 5, 25),
        date(2026, 6, 19),
        date(2026, 7, 3),  # Independence Day observed (July 4 is Saturday)
        date(2026, 9, 7),
        date(2026, 11, 26),
        date(2026, 12, 25),
        # 2027
        date(2027, 1, 1),
        date(2027, 1, 18),
        date(2027, 2, 15),
        date(2027, 3, 26),
        date(2027, 5, 31),
        date(2027, 6, 18),  # Juneteenth observed
        date(2027, 7, 5),  # Independence Day observed
        date(2027, 9, 6),
        date(2027, 11, 25),
        date(2027, 12, 24),  # Christmas observed
    }
)

EARLY_CLOSES: frozenset[date] = frozenset(
    {
        date(2025, 7, 3),
        date(2025, 11, 28),
        date(2025, 12, 24),
        date(2026, 11, 27),
        date(2026, 12, 24),
        date(2027, 11, 26),
    }
)


@dataclass(frozen=True)
class SessionInfo:
    session_date: date | None
    closed: bool
    reason: str
    open_at: datetime | None
    close_at: datetime | None
    first_entry_at: datetime | None
    last_entry_at: datetime | None
    flatten_at: datetime | None

    def entry_allowed(self, now_utc: datetime) -> bool:
        if self.closed or self.first_entry_at is None or self.last_entry_at is None:
            return False
        now = now_utc.astimezone(ET)
        return self.first_entry_at <= now < self.last_entry_at

    def flatten_due(self, now_utc: datetime) -> bool:
        if self.closed or self.flatten_at is None:
            return False
        return now_utc.astimezone(ET) >= self.flatten_at

    def in_regular_hours(self, now_utc: datetime) -> bool:
        if self.closed or self.open_at is None or self.close_at is None:
            return False
        now = now_utc.astimezone(ET)
        return self.open_at <= now < self.close_at


def _at(day: date, hh: int, mm: int) -> datetime:
    return datetime.combine(day, time(hh, mm), tzinfo=ET)


def session_for(now_utc: datetime, config: StrategyConfig | None = None) -> SessionInfo:
    if now_utc.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    cfg = config or StrategyConfig()
    local = now_utc.astimezone(ET)
    day = local.date()
    if day.weekday() >= 5:
        return SessionInfo(None, True, "WEEKEND", None, None, None, None, None)
    if day in HOLIDAYS:
        return SessionInfo(None, True, "HOLIDAY", None, None, None, None, None)
    close_h = 13 if day in EARLY_CLOSES else 16
    open_at = _at(day, 9, 30)
    close_at = _at(day, close_h, 0)
    first = open_at + timedelta(minutes=cfg.open_delay_minutes)
    last = close_at - timedelta(minutes=cfg.last_entry_minutes_before_close)
    flatten = close_at - timedelta(minutes=cfg.flatten_minutes_before_close)
    reason = "EARLY_CLOSE" if day in EARLY_CLOSES else "REGULAR"
    return SessionInfo(day, False, reason, open_at, close_at, first, last, flatten)


def et_date(now_utc: datetime) -> date:
    return now_utc.astimezone(ET).date()
