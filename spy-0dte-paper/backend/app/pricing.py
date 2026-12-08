"""Combo prices from two legs. This is a synthetic BBO, not a combo quote."""

from __future__ import annotations

from app.models import LegQuote, SyntheticBBO


def synthetic_bbo(long_leg: LegQuote, short_leg: LegQuote) -> SyntheticBBO:
    return SyntheticBBO(
        bid_ticks=long_leg.bid_ticks - short_leg.ask_ticks,
        ask_ticks=long_leg.ask_ticks - short_leg.bid_ticks,
    )


def synthetic_from_ticks(
    long_bid: int, long_ask: int, short_bid: int, short_ask: int
) -> SyntheticBBO:
    return SyntheticBBO(
        bid_ticks=long_bid - short_ask,
        ask_ticks=long_ask - short_bid,
    )


def entry_limit_ticks(syn: SyntheticBBO, style: str) -> tuple[int | None, str]:
    """Passive buy limit. Marketable limits are rejected, not clipped into a cross."""
    if style == "passive_bid":
        limit = syn.bid_ticks
    elif style == "bid_plus_one_tick":
        limit = syn.bid_ticks + 1
    elif style == "midpoint":
        limit = syn.mid_times_two // 2
    else:
        return None, "UNKNOWN_ENTRY_STYLE"
    if limit >= syn.ask_ticks:
        return None, "MARKETABLE_ENTRY"
    if limit <= 0:
        return None, "NON_POSITIVE_DEBIT"
    return limit, "OK"


def mid_reaches_limit(syn: SyntheticBBO, limit_ticks: int) -> bool:
    """True when the integer-average mid is at or through the limit."""
    return syn.mid_times_two >= limit_ticks * 2
