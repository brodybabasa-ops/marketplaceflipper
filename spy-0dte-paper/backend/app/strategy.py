"""Debit-vertical scanner. Weights are an uncalibrated heuristic.

Mean reversion uses only past quotes for its residual. It does not execute
unless it is the selected variant. There is no probability model.
"""

from __future__ import annotations

from collections import deque
from datetime import date, datetime

from app.config import StrategyConfig
from app.market_data import leg_issue, skew_ms, underlying_issue
from app.models import Decision, LegQuote, MarketSnapshot, RightName
from app.pricing import entry_limit_ticks, synthetic_bbo
from app.risk import expected_gross_cents, risk_on_limit

# Shadow-only heuristic. Not part of the locked initial risk config, and not fit.
MEAN_REVERSION = {
    "label": "UNCALIBRATED",
    "min_prior_samples": 5,
    "residual_ticks": -3,
    "spy_range_cents": 20,
    "probability_model": "NONE",
}

RANK_WEIGHTS = {
    "label": "UNCALIBRATED",
    "width_penalty_per_tick": 100,
    "size_bonus_cap": 50,
    "atm_penalty_per_dollar": 1,
    "probability_model": "NONE",
}


class CausalHistory:
    def __init__(self) -> None:
        self._mids: dict[str, deque[int]] = {}
        self._spy: deque[int] = deque(maxlen=20)

    def residual(self, spread_id: str, current_mid: int) -> int | None:
        prev = self._mids.get(spread_id)
        if prev is None or len(prev) < int(MEAN_REVERSION["min_prior_samples"]):
            return None
        average = sum(prev) // len(prev)
        return current_mid - average

    def consolidating(self) -> bool:
        if len(self._spy) < int(MEAN_REVERSION["min_prior_samples"]):
            return False
        return max(self._spy) - min(self._spy) <= int(MEAN_REVERSION["spy_range_cents"])

    def observe_spy(self, spy_mid: int) -> None:
        self._spy.append(spy_mid)

    def observe_spread(self, spread_id: str, mid: int) -> None:
        bucket = self._mids.setdefault(spread_id, deque(maxlen=20))
        bucket.append(mid)

    def mean_reversion_signal(self, spread_id: str, current_mid: int) -> bool:
        residual = self.residual(spread_id, current_mid)
        if residual is None:
            return False
        return residual <= int(MEAN_REVERSION["residual_ticks"]) and self.consolidating()


def spread_id(right: str, long_strike: int, short_strike: int, expiration: date) -> str:
    return f"{right}:{long_strike}:{short_strike}:{expiration.isoformat()}"


def _spot_ticks(snap: MarketSnapshot) -> int:
    return (snap.underlying.bid_ticks + snap.underlying.ask_ticks) // 2


def iter_verticals(snap: MarketSnapshot, config: StrategyConfig):
    grouped: dict[tuple[str, date], list[LegQuote]] = {}
    for leg in snap.legs:
        grouped.setdefault((leg.right, leg.expiration), []).append(leg)
    spot = _spot_ticks(snap)
    window = config.strike_window_dollars * 100
    for (right, _exp), legs in grouped.items():
        by_strike = {leg.strike_ticks: leg for leg in legs}
        for long_leg in legs:
            if abs(long_leg.strike_ticks - spot) > window:
                continue
            for short_strike, short_leg in by_strike.items():
                if short_leg.instrument_id == long_leg.instrument_id:
                    continue
                if right == "call" and short_strike <= long_leg.strike_ticks:
                    continue
                if right == "put" and short_strike >= long_leg.strike_ticks:
                    continue
                if abs(short_strike - spot) > window:
                    continue
                width = abs(short_strike - long_leg.strike_ticks) // 100
                if width < 1:
                    continue
                yield long_leg, short_leg, width


def evaluate_pair(
    long_leg: LegQuote,
    short_leg: LegQuote,
    snap: MarketSnapshot,
    config: StrategyConfig,
    now: datetime,
    *,
    expected_expiration: date | None,
    require_size: bool = True,
) -> Decision:
    width = abs(short_leg.strike_ticks - long_leg.strike_ticks) // 100
    sid = spread_id(long_leg.right, long_leg.strike_ticks, short_leg.strike_ticks, long_leg.expiration)
    base = dict(
        spread_id=sid,
        right=long_leg.right,
        long_strike_ticks=long_leg.strike_ticks,
        short_strike_ticks=short_leg.strike_ticks,
        width_dollars=width,
        expiration=long_leg.expiration,
        long_instrument_id=long_leg.instrument_id,
        short_instrument_id=short_leg.instrument_id,
    )

    def reject(reason: str, **details) -> Decision:
        return Decision(accepted=False, reason=reason, limit_ticks=None, synthetic=None, score=None, details=details, **base)

    if snap.underlying.symbol != "SPY" or long_leg.right not in ("call", "put"):
        return reject("NOT_SPY")
    if long_leg.right != short_leg.right:
        return reject("NOT_DEBIT_VERTICAL")
    if long_leg.expiration != short_leg.expiration:
        return reject("WRONG_EXPIRATION")
    if long_leg.right == "call" and short_leg.strike_ticks <= long_leg.strike_ticks:
        return reject("NOT_DEBIT_VERTICAL")
    if long_leg.right == "put" and short_leg.strike_ticks >= long_leg.strike_ticks:
        return reject("NOT_DEBIT_VERTICAL")
    if width < 1:
        return reject("WIDTH_NOT_POSITIVE")
    if config.width_mode != "dynamic":
        return reject("WIDTH_MODE")
    under = underlying_issue(snap.underlying, now=now, max_age_ms=config.quote_age_ms)
    if under:
        return reject(under)
    for leg in (long_leg, short_leg):
        issue = leg_issue(leg, now=now, max_age_ms=config.quote_age_ms, require_size=require_size)
        if issue:
            return reject(issue)
    skew = skew_ms(long_leg, short_leg)
    if skew is None:
        return reject("MISSING_TIMESTAMP")
    if skew > config.leg_skew_ms:
        return reject("QUOTE_SKEW", skew_ms=skew)
    if expected_expiration is None:
        return reject("SESSION_CLOSED")
    if long_leg.expiration != expected_expiration:
        return reject("WRONG_EXPIRATION")
    spot = _spot_ticks(snap)
    window = config.strike_window_dollars * 100
    if abs(long_leg.strike_ticks - spot) > window or abs(short_leg.strike_ticks - spot) > window:
        return reject("OUTSIDE_STRIKE_WINDOW")
    syn = synthetic_bbo(long_leg, short_leg)
    if syn.bid_ticks > syn.ask_ticks:
        return reject("QUOTE_CROSSED", synthetic_bid=syn.bid_ticks, synthetic_ask=syn.ask_ticks)
    if syn.bid_ticks <= 0 or syn.ask_ticks <= 0:
        return reject("NON_POSITIVE_DEBIT")
    if syn.width_ticks < config.min_quoted_width_ticks:
        return reject("WIDTH_TOO_TIGHT", width_ticks=syn.width_ticks)
    limit, limit_reason = entry_limit_ticks(syn, config.entry_style)
    if limit is None:
        return reject(limit_reason, synthetic_bid=syn.bid_ticks, synthetic_ask=syn.ask_ticks)
    if not (config.debit_min_ticks <= limit <= config.debit_max_ticks):
        return reject("DEBIT_OUT_OF_RANGE", limit_ticks=limit)
    risk_reason = risk_on_limit(config, limit, syn.ask_ticks)
    if risk_reason:
        return reject(
            risk_reason,
            limit_ticks=limit,
            recorded_ask_ticks=syn.ask_ticks,
            expected_gross_cents=expected_gross_cents(limit, syn.ask_ticks, config.qty),
            hurdle_cents=config.gross_hurdle_cents(),
        )
    sizes = [long_leg.bid_size, long_leg.ask_size, short_leg.bid_size, short_leg.ask_size]
    min_size = min(s for s in sizes if s is not None) if all(s is not None for s in sizes) else 0
    atm_dollars = abs(long_leg.strike_ticks - spot) // 100
    score = (
        10_000
        - int(RANK_WEIGHTS["width_penalty_per_tick"]) * syn.width_ticks
        + min(min_size, int(RANK_WEIGHTS["size_bonus_cap"]))
        - int(RANK_WEIGHTS["atm_penalty_per_dollar"]) * atm_dollars
    )
    return Decision(
        accepted=True,
        reason="ACCEPT",
        limit_ticks=limit,
        synthetic=syn,
        score=score,
        details={
            "weights": RANK_WEIGHTS,
            "min_size": min_size,
            "note": "heuristic rank only; not a probability",
        },
        **base,
    )


def scan(
    snap: MarketSnapshot,
    config: StrategyConfig,
    now: datetime,
    *,
    expected_expiration: date | None,
) -> list[Decision]:
    if snap.underlying.symbol != "SPY":
        return []
    decisions = [
        evaluate_pair(
            long_leg,
            short_leg,
            snap,
            config,
            now,
            expected_expiration=expected_expiration,
        )
        for long_leg, short_leg, _w in iter_verticals(snap, config)
    ]
    decisions.sort(key=lambda d: (d.accepted, d.score if d.score is not None else -10**9), reverse=True)
    return decisions


def select_for_execution(decisions: list[Decision], variant: str, history: CausalHistory) -> Decision | None:
    accepts = [d for d in decisions if d.accepted and d.limit_ticks is not None and d.synthetic is not None]
    if not accepts:
        return None
    if variant == "passive_capture":
        return accepts[0]
    if variant == "mean_reversion":
        for decision in accepts:
            assert decision.synthetic is not None
            mid = decision.synthetic.mid_times_two // 2
            if history.mean_reversion_signal(decision.spread_id, mid):
                return decision
        return None
    return None


def shadow_mean_reversion(decisions: list[Decision], history: CausalHistory, selected_variant: str) -> list[dict]:
    """Log the other variant. Does not change the execution choice."""
    rows = []
    if selected_variant == "mean_reversion":
        return rows
    for decision in decisions:
        if not decision.accepted or decision.synthetic is None:
            continue
        mid = decision.synthetic.mid_times_two // 2
        residual = history.residual(decision.spread_id, mid)
        signal = history.mean_reversion_signal(decision.spread_id, mid)
        if signal or residual is not None:
            rows.append(
                {
                    "spread_id": decision.spread_id,
                    "executed": False,
                    "signal": signal,
                    "residual_ticks": residual,
                    "weights": MEAN_REVERSION,
                    "probability_model": "NONE",
                }
            )
    return rows
