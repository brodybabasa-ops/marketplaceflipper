"""Scanner filters, risk locks, and the exchange session."""

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.calendar_nyse import session_for
from app.clocks import ManualClock
from app.config import StrategyConfig, default_config
from app.engine import Engine, EngineError
from app.money import net_pnl_cash_cents
from app.research import ANCHOR
from app.storage import Storage
from app.strategy import CausalHistory, MEAN_REVERSION, evaluate_pair, scan
from app.synthetic import example_vertical, leg, qualifying_vertical, snapshot


def _engine(**kwargs):
    clock = kwargs.pop("clock", ManualClock(ANCHOR))
    mode = kwargs.pop("mode", "replay")
    config = kwargs.pop("config", default_config())
    engine = Engine(config=config, clock=clock, storage=Storage(":memory:"), mode=mode)
    return engine, clock


def test_config_defaults_match_the_spec():
    cfg = default_config()
    assert cfg.symbol == "SPY"
    assert cfg.variant == "passive_capture"
    assert cfg.width_mode == "dynamic"
    assert cfg.strike_window_dollars == 5
    assert cfg.starting_cash_cents == 100_000
    assert cfg.qty == 1
    assert cfg.compound is False
    assert cfg.allow_overnight is False
    assert cfg.debit_min_ticks == 10 and cfg.debit_max_ticks == 200
    assert cfg.min_quoted_width_ticks == 4
    assert cfg.entry_style == "bid_plus_one_tick"
    assert cfg.stop_experiment_ticks is None
    assert cfg.entry_timeout_ms == 3000
    assert cfg.max_hold_ms == 3_600_000
    assert cfg.cooldown_ms == 1000
    assert cfg.max_position_risk_cents == 10_000
    assert cfg.max_daily_loss_cents == 2_500
    assert cfg.max_consecutive_losses == 3
    assert cfg.max_trades is None
    assert cfg.fee_per_leg_per_side_cents == 65
    assert cfg.min_gross_profit_cents == 500
    assert cfg.gross_hurdle_cents() == 760
    assert cfg.quote_age_ms == 1000 and cfg.leg_skew_ms == 500
    assert cfg.scanner_interval_ms == 0 and cfg.dashboard_interval_ms == 1000
    assert cfg.order_timer_ms == 1000
    assert cfg.open_delay_minutes == 15
    assert cfg.last_entry_minutes_before_close == 45
    assert cfg.flatten_minutes_before_close == 30
    assert cfg.round_trip_fees_cents == 260


def test_locked_fields_cannot_change():
    with pytest.raises(ValidationError):
        StrategyConfig(compound=True)
    with pytest.raises(ValidationError):
        StrategyConfig(qty=2)
    with pytest.raises(ValidationError):
        StrategyConfig(starting_cash_cents=200_000)
    with pytest.raises(ValidationError):
        StrategyConfig(fill_model="optimistic_touch")
    with pytest.raises(ValidationError):
        StrategyConfig(symbol="SPX")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        StrategyConfig(allow_overnight=True)
    with pytest.raises(ValidationError):
        StrategyConfig(max_trades=30)
    with pytest.raises(ValidationError):
        StrategyConfig(width_mode="fixed")  # type: ignore[arg-type]


def test_scanner_rejects_bad_quotes_and_a_target_that_does_not_clear_fees():
    when = ANCHOR
    base = qualifying_vertical(when)
    cfg = default_config()
    ok = scan(base, cfg, when, expected_expiration=when.astimezone(timezone.utc).date())
    # ANCHOR's calendar date in ET is 2026-12-08, which matches the fixture.
    assert any(row.accepted for row in ok)
    narrow = scan(example_vertical(when), cfg, when, expected_expiration=base.legs[0].expiration)
    assert narrow[0].reason == "TARGET_LEQ_FEES_PLUS_MIN_GROSS"
    assert narrow[0].details["expected_gross_cents"] == 400
    assert narrow[0].details["hurdle_cents"] == 760
    assert all(row.probability_model == "NONE" for row in ok)
    assert all(row.as_dict()["probability_model"] == "NONE" for row in ok)

    stale = example_vertical(when, long_source=when - timedelta(seconds=2))
    stale_rows = scan(stale, cfg, when, expected_expiration=base.legs[0].expiration)
    assert stale_rows[0].reason == "QUOTE_STALE"

    skew = example_vertical(when, short_source=when - timedelta(milliseconds=600))
    skew_rows = scan(skew, cfg, when, expected_expiration=base.legs[0].expiration)
    assert skew_rows[0].reason == "QUOTE_SKEW"

    crossed = example_vertical(when, long_bid=130, long_ask=120)
    assert scan(crossed, cfg, when, expected_expiration=base.legs[0].expiration)[0].reason == "QUOTE_CROSSED"

    rich = example_vertical(when, long_bid=400, long_ask=406, short_bid=100, short_ask=103)
    # synthetic bid 400-103=297, ask 406-100=306, limit 298 ticks = $2.98, above debit max and risk.
    reason = scan(rich, cfg, when, expected_expiration=base.legs[0].expiration)[0].reason
    assert reason in {"DEBIT_OUT_OF_RANGE", "MAX_POSITION_RISK"}


def test_credit_structure_and_wrong_symbol_are_rejected():
    when = ANCHOR
    # Long higher call and short lower call is not a debit call vertical.
    upside_down = snapshot(
        generation=1,
        when=when,
        legs=[
            leg(instrument_id="A", strike_ticks=50_100, right="call", bid_ticks=120, ask_ticks=123, when=when),
            leg(instrument_id="B", strike_ticks=50_000, right="call", bid_ticks=75, ask_ticks=77, when=when),
        ],
    )
    rows = scan(upside_down, default_config(), when, expected_expiration=EXAMPLE_DATE)
    assert rows == [] or all(not row.accepted for row in rows)

    other = example_vertical(when)
    # Build a QQQ underlying by replacing the snapshot underlying via a fresh snapshot.
    from app.synthetic import underlying

    qqq = snapshot(
        generation=1,
        when=when,
        legs=list(other.legs),
        under=underlying(when, symbol="QQQ"),
    )
    assert scan(qqq, default_config(), when, expected_expiration=EXAMPLE_DATE) == []


EXAMPLE_DATE = ANCHOR.astimezone(__import__("zoneinfo").ZoneInfo("America/New_York")).date()


def test_mean_reversion_residual_is_causal_and_not_executed_by_default():
    history = CausalHistory()
    for _ in range(6):
        history.observe_spy(50_000)
        history.observe_spread("call:1:2:2026-12-08", 50)
    residual = history.residual("call:1:2:2026-12-08", 40)
    assert residual == -10
    assert MEAN_REVERSION["probability_model"] == "NONE"
    assert MEAN_REVERSION["label"] == "UNCALIBRATED"
    engine, clock = _engine()
    engine.arm()
    engine.start()
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=1))
    assert engine.portfolio.working is not None
    assert engine.config.variant == "passive_capture"
    assert engine.last_shadow == [] or all(row["executed"] is False for row in engine.last_shadow)


def test_only_one_combo_and_no_compound_resize():
    engine, clock = _engine()
    engine.arm()
    engine.start()
    when = clock.now_utc()
    legs = list(qualifying_vertical(when).legs)
    legs.extend(
        [
            leg(instrument_id="P-L", strike_ticks=50_100, right="put", bid_ticks=100, ask_ticks=104, when=when),
            leg(instrument_id="P-S", strike_ticks=50_000, right="put", bid_ticks=50, ask_ticks=53, when=when),
        ]
    )
    engine.ingest(snapshot(generation=1, when=when, legs=legs))
    assert engine.portfolio.working is not None
    assert engine.portfolio.working.qty == 1
    assert len(engine.portfolio.working.quote_at_submit["source"] and engine.portfolio.orders) == 1
    clock.advance(1.2)
    engine.ingest(snapshot(generation=2, when=clock.now_utc(), legs=legs))
    assert len([o for o in engine.portfolio.orders if o.kind == "entry"]) == 1


def test_entry_timeout_cancels_without_a_fill():
    engine, clock = _engine()
    engine.arm()
    engine.start()
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=1))
    clock.advance(3.0)
    engine.tick()
    assert engine.machine == "CANCEL_PENDING"
    engine.tick()
    assert engine.machine == "IDLE"
    assert engine.portfolio.position is None
    assert engine.portfolio.reserved_cents == 0
    assert engine.portfolio.cash_cents == 100_000
    assert engine.portfolio.realized_pnl_cents == 0


def test_session_boundaries_and_holiday():
    regular = session_for(datetime(2026, 12, 8, 20, 14, tzinfo=timezone.utc))
    assert regular.entry_allowed(datetime(2026, 12, 8, 20, 14, tzinfo=timezone.utc))
    at_last = datetime(2026, 12, 8, 20, 15, tzinfo=timezone.utc)
    assert session_for(at_last).entry_allowed(at_last) is False
    before_open = datetime(2026, 12, 8, 14, 44, tzinfo=timezone.utc)
    assert session_for(before_open).entry_allowed(before_open) is False
    at_open_delay = datetime(2026, 12, 8, 14, 45, tzinfo=timezone.utc)
    assert session_for(at_open_delay).entry_allowed(at_open_delay) is True
    flatten = datetime(2026, 12, 8, 20, 30, tzinfo=timezone.utc)
    assert session_for(flatten).flatten_due(flatten) is True
    holiday = session_for(datetime(2026, 12, 25, 15, 0, tzinfo=timezone.utc))
    assert holiday.closed is True and holiday.reason == "HOLIDAY"
    weekend = session_for(datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc))
    assert weekend.closed is True
    early = datetime(2026, 11, 27, 17, 14, tzinfo=timezone.utc)
    assert session_for(early).entry_allowed(early) is True
    early_stop = datetime(2026, 11, 27, 17, 15, tzinfo=timezone.utc)
    assert session_for(early_stop).entry_allowed(early_stop) is False
    early_flat = datetime(2026, 11, 27, 17, 30, tzinfo=timezone.utc)
    assert session_for(early_flat).flatten_due(early_flat) is True


def test_consecutive_losses_halt_on_the_stop_experiment():
    config = default_config().model_copy(update={"stop_experiment_ticks": 5})
    engine, clock = _engine(config=config)
    engine.arm()
    engine.start()
    for generation in (1, 2, 3):
        _force_loss(engine, clock, generation)
    assert engine.halt_reason == "MAX_CONSECUTIVE_LOSSES"
    assert engine.run_state == "HALTED"
    assert engine.portfolio.realized_pnl_cents == -760 * 3
    with pytest.raises(EngineError):
        engine.resume()


def _force_loss(engine: Engine, clock: ManualClock, generation: int) -> None:
    base = generation * 10
    through = {"long_bid": 120, "long_ask": 124, "short_bid": 84, "short_ask": 84}
    stopped = {"long_bid": 119, "long_ask": 124, "short_bid": 84, "short_ask": 84}
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=base))
    clock.advance(0.25)
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=base + 1, **through))
    clock.advance(0.25)
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=base + 2, **stopped))
    clock.advance(0.25)
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=base + 3, **stopped))
    clock.advance(1.1)
    engine.tick()


def test_disconnect_cancels_entry_and_does_not_invent_a_close():
    engine, clock = _engine()
    engine.arm()
    engine.start()
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=1))
    engine.on_feed_disconnect()
    engine.tick()
    engine.tick()
    assert engine.portfolio.position is None
    assert engine.portfolio.realized_pnl_cents == 0
    assert engine.feed_connected is False

    engine2, clock2 = _engine()
    engine2.arm()
    engine2.start()
    engine2.ingest(qualifying_vertical(clock2.now_utc(), generation=1))
    clock2.advance(0.2)
    engine2.ingest(qualifying_vertical(clock2.now_utc(), generation=2, long_bid=120, long_ask=124, short_bid=84, short_ask=84))
    assert engine2.portfolio.position is not None
    realized = engine2.portfolio.realized_pnl_cents
    closed = len(engine2.portfolio.closed)
    engine2.on_feed_disconnect()
    assert engine2.portfolio.position is not None
    assert engine2.portfolio.position.price_uncertain is True
    assert engine2.portfolio.position.status == "open"
    assert engine2.portfolio.realized_pnl_cents == realized
    assert len(engine2.portfolio.closed) == closed


def test_restart_requires_resume_and_expired_0dte_is_not_a_close():
    clock = ManualClock(ANCHOR)
    storage = Storage(":memory:")
    engine = Engine(config=default_config(), clock=clock, storage=storage, mode="replay")
    engine.arm()
    engine.start()
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=1))
    clock.advance(0.2)
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=2, long_bid=120, long_ask=124, short_bid=84, short_ask=84))
    assert engine.portfolio.position is not None
    pnl = engine.portfolio.realized_pnl_cents
    restored = Engine(config=default_config(), clock=clock, storage=storage, mode="replay")
    restored.restore()
    assert restored.resume_required is True
    assert restored.portfolio.position is not None
    assert restored.portfolio.position.price_uncertain is True
    assert restored.portfolio.position.status == "open"
    assert restored.portfolio.realized_pnl_cents == pnl
    with pytest.raises(EngineError) as caught:
        restored.start()
    assert caught.value.code == "RESUME_REQUIRED"

    later = ManualClock(datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc))
    expired = Engine(config=default_config(), clock=later, storage=storage, mode="replay")
    expired.restore()
    assert expired.machine == "FAULT"
    assert expired.halt_reason == "CRITICAL_UNRESOLVED_0DTE"
    assert expired.portfolio.position is not None
    assert expired.portfolio.position.status == "open"
    assert expired.portfolio.realized_pnl_cents == pnl
    assert any(row["code"] == "CRITICAL_UNRESOLVED_0DTE" for row in expired.journal)


def test_config_edit_requires_pause_and_live_mode_stays_disarmed():
    engine, _clock = _engine()
    engine.arm()
    engine.start()
    with pytest.raises(EngineError) as caught:
        engine.update_config(default_config())
    assert caught.value.code == "PAUSE_REQUIRED"
    engine.pause()
    # Still working an entry? Not yet ingested, so flat. Pause allows the edit.
    engine.update_config(default_config().model_copy(update={"entry_style": "passive_bid"}))
    assert engine.config.entry_style == "passive_bid"

    live, _ = _engine(mode="live")
    assert live.data_sufficient is False
    with pytest.raises(EngineError) as blocked:
        live.arm()
    assert blocked.value.code == "DATA_INSUFFICIENT"
    assert "DATA INSUFFICIENT" in live._banner()
    assert "AUTH_REQUIRED" in live._banner()


def test_capture_backlog_pauses_entries():
    engine, clock = _engine()
    engine.arm()
    engine.start()
    engine.set_recording_backlog(51)
    assert engine.capture_valid is False
    assert engine.run_state == "PAUSED"
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=1))
    assert engine.portfolio.working is None
    engine.set_recording_backlog(0)
    assert engine.capture_valid is True
    assert engine.run_state == "PAUSED"
    engine.resume()
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=2))
    assert engine.portfolio.working is not None


def test_demo_quotes_are_rejected_in_live_mode_and_live_quotes_in_demo():
    engine, clock = _engine(mode="demo")
    engine.arm()
    engine.start()
    with pytest.raises(ValueError):
        example_vertical(clock.now_utc(), generation=1, source="robinhood")
    live_snap = qualifying_vertical(clock.now_utc(), generation=1)
    from app.models import MarketSnapshot

    snap = MarketSnapshot(
        underlying=live_snap.underlying,
        legs=live_snap.legs,
        generation=1,
        source="robinhood",
        label="LIVE",
        receipt_time=clock.now_utc(),
    )
    engine.ingest(snap)
    assert engine.portfolio.working is None
    assert any(row["code"] == "SOURCE_REJECTED" for row in engine.journal)


def test_pnl_helper_stays_on_integers():
    assert isinstance(net_pnl_cash_cents(44, 49, 1, 260), int)
    book = qualifying_vertical(ANCHOR)
    pair = evaluate_pair(
        book.legs[0],
        book.legs[1],
        book,
        default_config(),
        ANCHOR,
        expected_expiration=EXAMPLE_DATE,
    )
    assert pair.accepted is True
    assert pair.details["weights"]["probability_model"] == "NONE"
    assert "probability" not in pair.reason.lower()


def test_dynamic_width_and_no_trade_quota():
    when = ANCHOR
    base = qualifying_vertical(when)
    legs = list(base.legs) + [
        leg(instrument_id="W4", strike_ticks=49_600, right="call", bid_ticks=200, ask_ticks=215, when=when)
    ]
    book = snapshot(generation=1, when=when, legs=legs)
    rows = scan(book, default_config(), when, expected_expiration=EXAMPLE_DATE)
    accepted = [row for row in rows if row.accepted]
    assert {row.width_dollars for row in accepted} >= {1, 4}
    assert all(row.reason != "WIDTH_NOT_ALLOWED" for row in rows)

    engine, clock = _engine()
    engine.portfolio.trades = 40
    engine.arm()
    engine.start()
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=1))
    assert engine.portfolio.working is not None
    assert engine._entry_block(clock.now_utc()) in (None, "POSITION_OR_ORDER_OPEN")


def test_default_does_not_stop_and_hold_is_sixty_minutes():
    # 09:50 ET leaves room for a 60-minute hold before the 15:30 flatten.
    engine, clock = _engine(clock=ManualClock(datetime(2026, 12, 8, 14, 50, tzinfo=timezone.utc)))
    engine.arm()
    engine.start()
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=1))
    clock.advance(0.25)
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=2, long_bid=120, long_ask=124, short_bid=84, short_ask=84))
    assert engine.portfolio.position is not None
    assert engine.portfolio.position.initial_exit_ticks == 50
    assert engine.portfolio.working is not None
    assert engine.portfolio.working.rationale == "INITIAL_EXIT_ASK"
    assert engine.portfolio.working.limit_ticks == 50
    clock.advance(0.25)
    dipped = {"long_bid": 119, "long_ask": 124, "short_bid": 84, "short_ask": 84}
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=3, **dipped))
    assert engine.portfolio.position.status == "open"
    assert engine.portfolio.working.limit_ticks == 50
    assert engine.portfolio.realized_pnl_cents == 0
    clock.advance(30)
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=4, long_bid=120, long_ask=124, short_bid=84, short_ask=84))
    assert engine.portfolio.working.rationale == "INITIAL_EXIT_ASK"
    clock.advance(3_600)
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=5, long_bid=120, long_ask=124, short_bid=84, short_ask=84))
    assert engine.portfolio.position.status == "open"
    assert engine.portfolio.working.rationale == "MAX_HOLD"
    assert engine.portfolio.working.limit_ticks == 36
    assert engine.portfolio.realized_pnl_cents == 0
