"""One virtual combo at a time. Cash is reserved before a paper entry can work."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime


@dataclass
class WorkingOrder:
    id: str
    kind: str  # entry or exit
    side: str  # buy or sell
    limit_ticks: int
    qty: int
    spread_id: str
    right: str
    long_instrument_id: str
    short_instrument_id: str
    long_strike_ticks: int
    short_strike_ticks: int
    expiration: date
    fill_model: str
    status: str
    submitted_mono: float
    ack_mono: float
    submit_generation: int
    submitted_at: datetime
    rationale: str
    quote_at_submit: dict
    fees_cash_cents: int
    recorded_ask_ticks: int | None = None
    last_reason: str = ""
    filled_at: datetime | None = None
    fill_price_ticks: int | None = None
    validated: bool = False


@dataclass
class Position:
    id: str
    spread_id: str
    right: str
    long_instrument_id: str
    short_instrument_id: str
    long_strike_ticks: int
    short_strike_ticks: int
    expiration: date
    qty: int
    entry_debit_ticks: int
    fees_cash_cents: int
    opened_at: datetime
    opened_mono: float
    entry_order_id: str
    fill_model: str
    validated_entry: bool
    # Synthetic ask at the moment the entry was submitted. Initial exit is this or higher.
    initial_exit_ticks: int | None = None
    price_uncertain: bool = False
    conservative_bid_ticks: int | None = None
    conservative_ask_ticks: int | None = None
    status: str = "open"
    exit_credit_ticks: int | None = None
    closed_at: datetime | None = None
    net_pnl_cents: int | None = None
    validated_round_trip: bool = False


@dataclass
class Portfolio:
    starting_cash_cents: int = 100_000
    cash_cents: int = 100_000
    reserved_cents: int = 0
    realized_pnl_cents: int = 0
    consecutive_losses: int = 0
    trades: int = 0
    position: Position | None = None
    working: WorkingOrder | None = None
    orders: list[WorkingOrder] = field(default_factory=list)
    closed: list[Position] = field(default_factory=list)

    def flat(self) -> bool:
        return self.position is None and self.working is None
