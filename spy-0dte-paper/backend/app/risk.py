"""Entry permission and loss checks. Pause blocks new entries only."""

from __future__ import annotations

from app.config import StrategyConfig
from app.money import max_loss_cash_cents, net_pnl_cash_cents
from app.portfolio import Portfolio


def entries_blocked(
    *,
    config: StrategyConfig,
    portfolio: Portfolio,
    run_state: str,
    capture_valid: bool,
    data_sufficient: bool,
    mode: str,
    resume_required: bool,
    cooldown_until: float,
    now_mono: float,
    in_entry_window: bool,
    halt_reason: str | None,
) -> str | None:
    if halt_reason:
        return halt_reason
    if resume_required:
        return "RESUME_REQUIRED"
    if run_state != "RUNNING":
        return "NOT_RUNNING"
    if not capture_valid:
        return "CAPTURE_INVALID"
    if mode == "live" and not data_sufficient:
        return "DATA_INSUFFICIENT"
    if portfolio.position is not None or portfolio.working is not None:
        return "POSITION_OR_ORDER_OPEN"
    if not in_entry_window:
        return "OUTSIDE_ENTRY_WINDOW"
    if now_mono < cooldown_until:
        return "COOLDOWN"
    if config.max_trades is not None and portfolio.trades >= config.max_trades:
        return "MAX_TRADES"
    if portfolio.consecutive_losses >= config.max_consecutive_losses:
        return "MAX_CONSECUTIVE_LOSSES"
    unrealized = conservative_unrealized(config, portfolio)
    if unrealized is None and portfolio.position is not None:
        return "PRICE_UNCERTAIN"
    total = portfolio.realized_pnl_cents + (unrealized or 0)
    if total <= -config.max_daily_loss_cents:
        return "MAX_DAILY_LOSS"
    return None


def conservative_unrealized(config: StrategyConfig, portfolio: Portfolio) -> int | None:
    pos = portfolio.position
    if pos is None:
        return 0
    if pos.price_uncertain or pos.conservative_bid_ticks is None:
        return None
    return net_pnl_cash_cents(
        pos.entry_debit_ticks,
        pos.conservative_bid_ticks,
        pos.qty,
        pos.fees_cash_cents,
    )


def expected_gross_cents(limit_ticks: int, recorded_ask_ticks: int, qty: int) -> int:
    """Gross dollars if the exit fills at the ask recorded at entry.

    Posting the exit higher than that ask is allowed later. It is not used to
    manufacture enough edge to pass this check.
    """
    edge = recorded_ask_ticks - limit_ticks
    if edge <= 0:
        return 0
    return edge * 100 * qty


def risk_on_limit(config: StrategyConfig, limit_ticks: int, recorded_ask_ticks: int) -> str | None:
    loss = max_loss_cash_cents(limit_ticks, config.qty, config.round_trip_fees_cents)
    if loss > config.max_position_risk_cents:
        return "MAX_POSITION_RISK"
    gross = expected_gross_cents(limit_ticks, recorded_ask_ticks, config.qty)
    # Must clear fees plus the $5 gross minimum. Equal to the hurdle is a reject.
    if gross <= config.gross_hurdle_cents():
        return "TARGET_LEQ_FEES_PLUS_MIN_GROSS"
    return None
