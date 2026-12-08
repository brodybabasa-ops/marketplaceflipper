"""Paper fill models.

Conservative trade-through is the default. A buy fills only when a later
eligible quote has synthetic ask at or through the limit. A bid touch or a
mid touch is not a fill. The submit snapshot never fills.

Optimistic touch is a diagnostic. It stays off unless the config flag is set,
and its fills are excluded from validated results.

The calibrated passive model has no calibration data in v1. It does not fill.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.models import SyntheticBBO
from app.pricing import mid_reaches_limit


@dataclass(frozen=True)
class FillDecision:
    filled: bool
    price_ticks: int | None
    reason: str
    validated: bool


def evaluate_fill(
    *,
    side: str,
    limit_ticks: int,
    synthetic: SyntheticBBO,
    model: str,
    quote_generation: int,
    submit_generation: int,
    event_mono: float,
    submit_mono: float,
    ack_mono: float,
    optimistic_enabled: bool,
    source: str,
) -> FillDecision:
    if quote_generation <= submit_generation or event_mono <= submit_mono:
        return FillDecision(False, None, "SUBMIT_SNAPSHOT", False)
    if event_mono < ack_mono:
        return FillDecision(False, None, "ACK_DELAY", False)
    if synthetic.bid_ticks <= 0 or synthetic.ask_ticks <= 0:
        return FillDecision(False, None, "QUOTE_UNUSABLE", False)
    if synthetic.bid_ticks > synthetic.ask_ticks:
        return FillDecision(False, None, "QUOTE_CROSSED", False)

    if model == "optimistic_touch":
        if not optimistic_enabled:
            return FillDecision(False, None, "OPTIMISTIC_DISABLED", False)
        return _optimistic(side, limit_ticks, synthetic)

    if model == "calibrated_passive_exploratory":
        # No trade-print or queue calibration is shipped. Do not invent one.
        return FillDecision(False, None, "NOT_CALIBRATED", False)

    if model != "conservative_trade_through":
        return FillDecision(False, None, "UNKNOWN_MODEL", False)

    return _conservative(side, limit_ticks, synthetic, source)


def _conservative(
    side: str, limit_ticks: int, synthetic: SyntheticBBO, source: str
) -> FillDecision:
    # Validated only marks the fill rule, not profitability, and only for
    # live-data paper. Demo and replay stay unvalidated.
    validated = source == "robinhood"
    if side == "buy":
        bid_or_mid = synthetic.bid_ticks >= limit_ticks or mid_reaches_limit(synthetic, limit_ticks)
        if synthetic.ask_ticks <= limit_ticks:
            return FillDecision(True, limit_ticks, "ASK_THROUGH_LIMIT", validated)
        if bid_or_mid:
            return FillDecision(False, None, "BID_OR_MID_TOUCH", False)
        return FillDecision(False, None, "NOT_THROUGH", False)
    if side == "sell":
        if synthetic.bid_ticks >= limit_ticks:
            return FillDecision(True, limit_ticks, "BID_THROUGH_LIMIT", validated)
        if synthetic.ask_ticks <= limit_ticks or mid_reaches_limit(synthetic, limit_ticks):
            return FillDecision(False, None, "ASK_OR_MID_TOUCH", False)
        return FillDecision(False, None, "NOT_THROUGH", False)
    return FillDecision(False, None, "BAD_SIDE", False)


def _optimistic(side: str, limit_ticks: int, synthetic: SyntheticBBO) -> FillDecision:
    # Diagnostic path. Never validated.
    if side == "buy":
        if synthetic.bid_ticks >= limit_ticks or mid_reaches_limit(synthetic, limit_ticks):
            return FillDecision(True, limit_ticks, "OPTIMISTIC_TOUCH", False)
        if synthetic.ask_ticks <= limit_ticks:
            return FillDecision(True, limit_ticks, "OPTIMISTIC_TOUCH", False)
        return FillDecision(False, None, "NOT_THROUGH", False)
    if side == "sell" and (
        synthetic.bid_ticks >= limit_ticks or mid_reaches_limit(synthetic, limit_ticks)
    ):
        return FillDecision(True, limit_ticks, "OPTIMISTIC_TOUCH", False)
    return FillDecision(False, None, "NOT_THROUGH", False)
