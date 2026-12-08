"""Paper research configuration.

Brody's defaults override the earlier experimental settings where they
conflict. This is not a calibrated strategy and it is not a profitability claim.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

CONFIG_VERSION = "brody-1"
FillModelName = Literal[
    "conservative_trade_through",
    "calibrated_passive_exploratory",
    "optimistic_touch",
]
# Bid, or one tick above the bid. Midpoint remains available only as a paused edit.
EntryStyle = Literal["passive_bid", "bid_plus_one_tick", "midpoint"]
VariantName = Literal["passive_capture", "mean_reversion"]


class StrategyConfig(BaseModel):
    """SPY 0DTE long debit verticals only. One combo. $1,000 virtual cash."""

    model_config = ConfigDict(extra="forbid")

    config_version: str = CONFIG_VERSION
    symbol: Literal["SPY"] = "SPY"
    variant: VariantName = "passive_capture"
    # Strike width is whatever vertical fits inside the window. Not 1/2/3/5 only.
    width_mode: Literal["dynamic"] = "dynamic"
    strike_window_dollars: int = 5
    starting_cash_cents: int = 100_000
    qty: int = 1
    compound: bool = False
    allow_overnight: bool = False
    debit_min_ticks: int = 10
    debit_max_ticks: int = 200
    min_quoted_width_ticks: int = 4
    # Default is slightly above the bid. passive_bid is the other Brody entry.
    entry_style: EntryStyle = "bid_plus_one_tick"
    entry_timeout_ms: int = 3000
    # Sixty minutes. The old 30-second hold was an experiment.
    max_hold_ms: int = 3_600_000
    cooldown_ms: int = 1000
    max_position_risk_cents: int = 10_000
    max_daily_loss_cents: int = 2_500
    max_consecutive_losses: int = 3
    # No fixed trade quota. Entries happen when a candidate qualifies.
    max_trades: int | None = None
    fee_per_leg_per_side_cents: int = 65
    # Minimum expected gross profit per spread, before fees.
    min_gross_profit_cents: int = 500
    # None means the default book has no stop. A number is an uncalibrated experiment.
    stop_experiment_ticks: int | None = None
    quote_age_ms: int = 1000
    leg_skew_ms: int = 500
    # 0 = scan every fresh snapshot (continuous monitoring).
    scanner_interval_ms: int = 0
    dashboard_interval_ms: int = 1000
    # Heartbeat when no quote arrived. Quote events are still evaluated on arrival.
    order_timer_ms: int = 1000
    submit_ack_delay_ms: int = 150
    open_delay_minutes: int = 15
    last_entry_minutes_before_close: int = 45
    flatten_minutes_before_close: int = 30
    fill_model: FillModelName = "conservative_trade_through"
    optimistic_touch_enabled: bool = False

    @model_validator(mode="after")
    def _locked(self) -> "StrategyConfig":
        if self.symbol != "SPY":
            raise ValueError("SPY only")
        if self.qty != 1:
            raise ValueError("one spread, quantity 1")
        if self.compound:
            raise ValueError("compounding is disabled")
        if self.allow_overnight:
            raise ValueError("overnight positions are never allowed")
        if self.width_mode != "dynamic":
            raise ValueError("spread width is dynamic")
        if self.starting_cash_cents != 100_000:
            raise ValueError("starting cash is fixed at $1,000")
        if self.strike_window_dollars != 5:
            raise ValueError("strike window is fixed at $5")
        if self.min_gross_profit_cents != 500:
            raise ValueError("minimum expected gross profit is $5 per spread")
        if self.max_trades is not None:
            raise ValueError("there is no fixed trade quota")
        if self.fill_model == "optimistic_touch" and not self.optimistic_touch_enabled:
            raise ValueError("optimistic touch stays off unless explicitly enabled")
        if self.optimistic_touch_enabled and self.fill_model != "optimistic_touch":
            raise ValueError("optimistic flag requires the optimistic diagnostic model")
        positive = (
            "debit_min_ticks",
            "debit_max_ticks",
            "min_quoted_width_ticks",
            "entry_timeout_ms",
            "max_hold_ms",
            "cooldown_ms",
            "max_position_risk_cents",
            "max_daily_loss_cents",
            "max_consecutive_losses",
            "fee_per_leg_per_side_cents",
            "min_gross_profit_cents",
            "quote_age_ms",
            "leg_skew_ms",
            "dashboard_interval_ms",
            "order_timer_ms",
            "submit_ack_delay_ms",
            "open_delay_minutes",
            "last_entry_minutes_before_close",
            "flatten_minutes_before_close",
        )
        for name in positive:
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")
        if self.scanner_interval_ms < 0:
            raise ValueError("scanner interval cannot be negative")
        if self.stop_experiment_ticks is not None and self.stop_experiment_ticks <= 0:
            raise ValueError("stop experiment distance must be positive")
        if self.debit_min_ticks > self.debit_max_ticks:
            raise ValueError("debit range is inverted")
        if self.open_delay_minutes >= 120:
            raise ValueError("open delay is not a session")
        return self

    @property
    def round_trip_fees_cents(self) -> int:
        return self.fee_per_leg_per_side_cents * 2 * 2 * self.qty

    def gross_hurdle_cents(self) -> int:
        """Fees plus the $5 gross minimum. Expected gross must clear this."""
        return self.round_trip_fees_cents + self.min_gross_profit_cents


def default_config() -> StrategyConfig:
    return StrategyConfig()
