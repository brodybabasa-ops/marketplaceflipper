"""Quote quality gates. Missing timestamps block any model that needs age."""

from __future__ import annotations

from datetime import datetime

from app.models import LegQuote, UnderlyingQuote


def age_ms(source_time: datetime | None, receipt_time: datetime, now: datetime) -> int | None:
    if source_time is None:
        return None
    receipt_age = int((receipt_time - source_time).total_seconds() * 1000)
    wall_age = int((now - source_time).total_seconds() * 1000)
    return max(receipt_age, wall_age)


def leg_issue(
    leg: LegQuote,
    *,
    now: datetime,
    max_age_ms: int,
    require_size: bool,
) -> str | None:
    if leg.multiplier != 100:
        return "NONSTANDARD_DELIVERABLE"
    if leg.right not in ("call", "put"):
        return "QUOTE_MALFORMED"
    if leg.bid_ticks <= 0 or leg.ask_ticks <= 0:
        return "QUOTE_MALFORMED"
    if leg.bid_ticks > leg.ask_ticks:
        return "QUOTE_CROSSED"
    if leg.source_time is None:
        return "MISSING_TIMESTAMP"
    if leg.source_time.tzinfo is None or leg.receipt_time.tzinfo is None:
        return "QUOTE_MALFORMED"
    age = age_ms(leg.source_time, leg.receipt_time, now)
    if age is None:
        return "MISSING_TIMESTAMP"
    if age > max_age_ms or age < -50:
        return "QUOTE_STALE"
    if require_size and (
        leg.bid_size is None
        or leg.ask_size is None
        or leg.bid_size < 0
        or leg.ask_size < 0
    ):
        return "MISSING_SIZE"
    return None


def underlying_issue(
    quote: UnderlyingQuote,
    *,
    now: datetime,
    max_age_ms: int,
) -> str | None:
    if quote.symbol != "SPY":
        return "NOT_SPY"
    if quote.bid_ticks <= 0 or quote.ask_ticks <= 0:
        return "QUOTE_MALFORMED"
    if quote.bid_ticks > quote.ask_ticks:
        return "QUOTE_CROSSED"
    if quote.source_time is None:
        return "MISSING_TIMESTAMP"
    age = age_ms(quote.source_time, quote.receipt_time, now)
    if age is None or age > max_age_ms or age < -50:
        return "QUOTE_STALE" if age is not None else "MISSING_TIMESTAMP"
    return None


def skew_ms(a: LegQuote, b: LegQuote) -> int | None:
    if a.source_time is None or b.source_time is None:
        return None
    return abs(int((a.source_time - b.source_time).total_seconds() * 1000))
