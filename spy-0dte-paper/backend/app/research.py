"""Replay and the synthetic reference fixture.

The fixture checks fill accounting. It is not a backtest and it is not evidence
that the strategy makes money.
"""

from __future__ import annotations

from datetime import datetime, timezone

from app.clocks import ManualClock
from app.config import StrategyConfig, default_config
from app.engine import Engine
from app.money import DISCLAIMER
from app.storage import Storage
from app.synthetic import example_vertical, qualifying_vertical

ANCHOR = datetime(2026, 12, 8, 19, 55, tzinfo=timezone.utc)
FIXTURE_LABEL = "SYNTHETIC FIXTURE — NOT A PROFITABILITY RESULT"


class ReplayRejected(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _engine(config: StrategyConfig | None = None) -> tuple[Engine, ManualClock]:
    clock = ManualClock(ANCHOR)
    engine = Engine(
        config=config or default_config(),
        clock=clock,
        storage=Storage(":memory:"),
        mode="replay",
    )
    engine.arm()
    engine.start()
    return engine, clock


def _ingest(engine: Engine, clock: ManualClock, generation: int, *, qualifying: bool = True, **prices) -> None:
    builder = qualifying_vertical if qualifying else example_vertical
    engine.ingest(builder(clock.now_utc(), generation=generation, **prices))


def run_narrow_reject_case(config: StrategyConfig | None = None) -> dict:
    """The 0.43/0.48 example does not clear fees plus $5 gross. It is not entered."""
    engine, clock = _engine(config)
    _ingest(engine, clock, 1, qualifying=False)
    summary = _summary("narrow_rejected", engine)
    summary["scanner_reason"] = None if not engine.last_decisions else engine.last_decisions[0].reason
    return summary


def run_ask_exit_case(config: StrategyConfig | None = None) -> dict:
    """Entry at bid+one. Initial exit is the ask recorded on the submit quote (0.50)."""
    engine, clock = _engine(config)
    _ingest(engine, clock, 1)
    clock.advance(0.20)
    # Bid touches the 0.40 limit. Ask stays at 0.50. Not a fill.
    _ingest(engine, clock, 2, long_bid=122, long_ask=130, short_bid=80, short_ask=81)
    clock.advance(0.05)
    # Ask trades through 0.40. Bid 0.36 stays above a 5-tick experiment stop from 0.40.
    _ingest(engine, clock, 3, long_bid=120, long_ask=124, short_bid=84, short_ask=84)
    clock.advance(0.20)
    # Bid reaches the recorded ask. This snapshot only submits or rests; the fill is later.
    _ingest(engine, clock, 4, long_bid=180, long_ask=190, short_bid=80, short_ask=90)
    clock.advance(0.20)
    _ingest(engine, clock, 5, long_bid=180, long_ask=190, short_bid=80, short_ask=90)
    summary = _summary("ask_exit_path", engine)
    summary["initial_exit_ticks"] = None if not engine.portfolio.closed else engine.portfolio.closed[-1].initial_exit_ticks
    return summary


def run_touch_case(config: StrategyConfig | None = None) -> dict:
    """Bid and mid can touch the buy limit. That is not a fill."""
    engine, clock = _engine(config)
    _ingest(engine, clock, 1)
    clock.advance(0.20)
    _ingest(engine, clock, 2, long_bid=122, long_ask=130, short_bid=80, short_ask=81)
    clock.advance(0.20)
    # Combo 0.36/0.44. Mid is 0.40. Ask is still above a 0.40 buy.
    _ingest(engine, clock, 3, long_bid=120, long_ask=128, short_bid=84, short_ask=84)
    return _summary("touch_no_fill", engine)


def run_stop_experiment_case() -> dict:
    """A stop distance is optional research. It is not the default and it is not calibrated."""
    config = default_config().model_copy(update={"stop_experiment_ticks": 5})
    engine, clock = _engine(config)
    _ingest(engine, clock, 1)
    clock.advance(0.25)
    _ingest(engine, clock, 2, long_bid=120, long_ask=124, short_bid=84, short_ask=84)
    clock.advance(0.25)
    # Bid 0.35 is five ticks under the 0.40 entry. Conservative sell, not a mid mark.
    _ingest(engine, clock, 3, long_bid=119, long_ask=124, short_bid=84, short_ask=84)
    clock.advance(0.25)
    _ingest(engine, clock, 4, long_bid=119, long_ask=124, short_bid=84, short_ask=84)
    summary = _summary("stop_experiment", engine)
    summary["calibrated"] = False
    summary["default_config"] = False
    return summary


def run_reference_bundle() -> dict:
    return {
        "label": FIXTURE_LABEL,
        "profitability_claim": False,
        "disclaimer": DISCLAIMER,
        "note": (
            "Synthetic accounting checks for Brody's paper defaults. "
            "The narrow 0.43/0.48 book is rejected. "
            "The stop path is an uncalibrated experiment, not the default. "
            "Do not read any row as evidence the strategy makes money."
        ),
        "weights": "UNCALIBRATED",
        "stop_is_calibrated": False,
        "narrow_book": run_narrow_reject_case(),
        "ask_exit": run_ask_exit_case(),
        "touch": run_touch_case(),
        "stop_experiment": run_stop_experiment_case(),
    }


def play_events(engine: Engine, events: list[dict]) -> dict:
    """Play an imported event list. Missing fields are an error, not a guessed price."""
    if engine.mode != "replay":
        raise ReplayRejected("MODE")
    for index, event in enumerate(events):
        label = event.get("label")
        if label not in ("SYNTHETIC", "RECORDED"):
            raise ReplayRejected("UNLABELED")
        kind = event.get("type")
        if kind == "advance":
            if "seconds" not in event:
                raise ReplayRejected("MISSING_FIELD")
            engine.clock.advance(float(event["seconds"]))
            engine.tick()
        elif kind == "quote":
            required = ("generation", "long_bid", "long_ask", "short_bid", "short_ask")
            if any(k not in event for k in required):
                raise ReplayRejected("MISSING_FIELD")
            engine.ingest(
                example_vertical(
                    engine.clock.now_utc(),
                    generation=int(event["generation"]),
                    long_bid=int(event["long_bid"]),
                    long_ask=int(event["long_ask"]),
                    short_bid=int(event["short_bid"]),
                    short_ask=int(event["short_ask"]),
                    source="replay",
                )
            )
        else:
            raise ReplayRejected("UNKNOWN_EVENT")
        _ = index
    return {
        "label": "REPLAY — RECORDED EVENTS — SIMULATED PAPER" if events and events[0].get("label") == "RECORDED" else FIXTURE_LABEL,
        "events": len(events),
        "performance": engine.performance_view(),
        "profitability_claim": False,
    }


def _summary(name: str, engine: Engine) -> dict:
    closed = engine.portfolio.closed[-1] if engine.portfolio.closed else None
    working = engine.portfolio.working
    return {
        "name": name,
        "label": FIXTURE_LABEL,
        "filled": closed is not None,
        "position_open": engine.portfolio.position is not None,
        "entry_working": working is not None and working.kind == "entry",
        "last_reason": None if working is None else working.last_reason,
        "entry_debit_ticks": None if closed is None else closed.entry_debit_ticks,
        "exit_credit_ticks": None if closed is None else closed.exit_credit_ticks,
        "fees_cents": None if closed is None else closed.fees_cash_cents,
        "net_pnl_cents": 0 if closed is None else closed.net_pnl_cents,
        "cash_cents": engine.portfolio.cash_cents,
        "validated": False if closed is None else closed.validated_round_trip,
        "profitability_claim": False,
        "disclaimer": DISCLAIMER,
    }
