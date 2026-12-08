"""Labeled synthetic books for tests, demo, and the reference accounting fixture.

Nothing in this module is a market print.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from app.models import LegQuote, MarketSnapshot, UnderlyingQuote

EXAMPLE_EXPIRATION = date(2026, 12, 8)


def leg(
    *,
    instrument_id: str,
    strike_ticks: int,
    right: str,
    bid_ticks: int,
    ask_ticks: int,
    when: datetime,
    expiration: date = EXAMPLE_EXPIRATION,
    size: int | None = 10,
    source_time: datetime | None = None,
    multiplier: int = 100,
) -> LegQuote:
    return LegQuote(
        instrument_id=instrument_id,
        strike_ticks=strike_ticks,
        right=right,  # type: ignore[arg-type]
        bid_ticks=bid_ticks,
        ask_ticks=ask_ticks,
        bid_size=size,
        ask_size=size,
        source_time=when if source_time is None else source_time,
        receipt_time=when,
        expiration=expiration,
        multiplier=multiplier,
    )


def underlying(
    when: datetime,
    bid_ticks: int = 49_990,
    ask_ticks: int = 50_010,
    *,
    symbol: str = "SPY",
    source_time: datetime | None = None,
) -> UnderlyingQuote:
    return UnderlyingQuote(
        symbol=symbol,
        bid_ticks=bid_ticks,
        ask_ticks=ask_ticks,
        bid_size=100,
        ask_size=100,
        source_time=when if source_time is None else source_time,
        receipt_time=when,
    )


def snapshot(
    *,
    generation: int,
    when: datetime,
    legs: list[LegQuote],
    source: str = "replay",
    label: str = "SYNTHETIC",
    under: UnderlyingQuote | None = None,
) -> MarketSnapshot:
    return MarketSnapshot(
        underlying=under or underlying(when),
        legs=tuple(legs),
        generation=generation,
        source=source,  # type: ignore[arg-type]
        label=label,  # type: ignore[arg-type]
        receipt_time=when,
    )


def example_vertical(
    when: datetime,
    *,
    long_bid: int = 120,
    long_ask: int = 123,
    short_bid: int = 75,
    short_ask: int = 77,
    generation: int = 1,
    source: str = "replay",
    long_source: datetime | None = None,
    short_source: datetime | None = None,
    size: int | None = 10,
    right: str = "call",
    long_strike: int = 50_000,
    short_strike: int = 50_100,
) -> MarketSnapshot:
    long_leg = leg(
        instrument_id="SYN-L",
        strike_ticks=long_strike,
        right=right,
        bid_ticks=long_bid,
        ask_ticks=long_ask,
        when=when,
        source_time=long_source,
        size=size,
    )
    short_leg = leg(
        instrument_id="SYN-S",
        strike_ticks=short_strike,
        right=right,
        bid_ticks=short_bid,
        ask_ticks=short_ask,
        when=when,
        source_time=short_source,
        size=size,
    )
    return snapshot(generation=generation, when=when, legs=[long_leg, short_leg], source=source, label="SYNTHETIC")


def qualifying_vertical(when: datetime, *, generation: int = 1, **prices) -> MarketSnapshot:
    """A wide synthetic book whose ask-at-entry clears fees plus $5 gross.

    Default shape: long 1.20/1.30, short 0.80/0.81 → combo bid 0.39, ask 0.50.
    Bid-plus-one entry is 0.40. Expected gross is $10, above the $7.60 hurdle.
    """
    defaults = {
        "long_bid": 120,
        "long_ask": 130,
        "short_bid": 80,
        "short_ask": 81,
    }
    defaults.update(prices)
    return example_vertical(when, generation=generation, **defaults)


def shifted(when: datetime, seconds: float) -> datetime:
    return when + timedelta(seconds=seconds)
