"""Spec accounting identity and the passive fill rule."""

from datetime import timedelta, timezone

from app.clocks import ManualClock
from app.config import default_config
from app.engine import Engine
from app.execution import evaluate_fill
from app.money import cash_cents_to_str, net_pnl_cash_cents, parse_exact_cent_ticks
from app.pricing import entry_limit_ticks, synthetic_from_ticks
from app.research import (
    ANCHOR,
    run_ask_exit_case,
    run_narrow_reject_case,
    run_stop_experiment_case,
    run_touch_case,
)
from app.storage import Storage
from app.synthetic import qualifying_vertical


def test_synthetic_bbo_and_net_pnl_identity():
    syn = synthetic_from_ticks(120, 123, 75, 77)
    assert syn.bid_ticks == 43
    assert syn.ask_ticks == 48
    assert syn.width_ticks == 5
    fees = default_config().round_trip_fees_cents
    assert fees == 260
    assert net_pnl_cash_cents(44, 49, 1, fees) == 240
    assert net_pnl_cash_cents(44, 39, 1, fees) == -760
    assert cash_cents_to_str(240) == "2.40"
    assert cash_cents_to_str(-760) == "-7.60"
    limit, reason = entry_limit_ticks(syn, "bid_plus_one_tick")
    assert reason == "OK"
    assert limit == 44


def test_option_prices_reject_floats_and_off_tick():
    assert parse_exact_cent_ticks("1.20") == 120
    assert parse_exact_cent_ticks("0.75") == 75
    try:
        parse_exact_cent_ticks(1.20)
        raise AssertionError("float should be rejected")
    except Exception as exc:
        assert "float" in str(exc)


def test_brody_exit_and_stop_experiment_do_not_claim_profit():
    rejected = run_narrow_reject_case()
    assert rejected["filled"] is False
    assert rejected["entry_working"] is False
    assert rejected["scanner_reason"] == "TARGET_LEQ_FEES_PLUS_MIN_GROSS"
    assert rejected["cash_cents"] == 100_000
    assert rejected["profitability_claim"] is False

    opened = run_ask_exit_case()
    assert opened["filled"] is True
    assert opened["entry_debit_ticks"] == 40
    assert opened["initial_exit_ticks"] == 50
    assert opened["exit_credit_ticks"] == 50
    assert opened["fees_cents"] == 260
    assert opened["net_pnl_cents"] == 740
    assert opened["cash_cents"] == 100_000 + 740
    assert opened["validated"] is False
    assert opened["profitability_claim"] is False

    experiment = run_stop_experiment_case()
    assert experiment["default_config"] is False
    assert experiment["calibrated"] is False
    assert experiment["filled"] is True
    assert experiment["entry_debit_ticks"] == 40
    assert experiment["exit_credit_ticks"] == 35
    assert experiment["net_pnl_cents"] == -760
    assert experiment["profitability_claim"] is False


def test_bid_or_mid_touch_does_not_fill_and_submit_snapshot_does_not_fill():
    touch = run_touch_case()
    assert touch["filled"] is False
    assert touch["position_open"] is False
    assert touch["entry_working"] is True
    assert touch["last_reason"] == "BID_OR_MID_TOUCH"
    assert touch["cash_cents"] == 100_000
    assert touch["net_pnl_cents"] == 0

    syn = synthetic_from_ticks(121, 124, 75, 77)  # bid 44, ask 49
    no = evaluate_fill(
        side="buy",
        limit_ticks=44,
        synthetic=syn,
        model="conservative_trade_through",
        quote_generation=2,
        submit_generation=1,
        event_mono=1.0,
        submit_mono=0.0,
        ack_mono=0.15,
        optimistic_enabled=False,
        source="replay",
    )
    assert no.filled is False
    assert no.reason == "BID_OR_MID_TOUCH"

    mid = synthetic_from_ticks(120, 123, 77, 78)  # bid 42, ask 46, mid 44
    mid_touch = evaluate_fill(
        side="buy",
        limit_ticks=44,
        synthetic=mid,
        model="conservative_trade_through",
        quote_generation=3,
        submit_generation=1,
        event_mono=1.2,
        submit_mono=0.0,
        ack_mono=0.15,
        optimistic_enabled=False,
        source="replay",
    )
    assert mid_touch.filled is False
    assert mid_touch.reason == "BID_OR_MID_TOUCH"

    same = evaluate_fill(
        side="buy",
        limit_ticks=44,
        synthetic=synthetic_from_ticks(120, 123, 79, 80),
        model="conservative_trade_through",
        quote_generation=1,
        submit_generation=1,
        event_mono=0.0,
        submit_mono=0.0,
        ack_mono=0.15,
        optimistic_enabled=False,
        source="replay",
    )
    assert same.filled is False
    assert same.reason == "SUBMIT_SNAPSHOT"


def test_engine_ignores_a_through_quote_until_ack_delay_elapses():
    clock = ManualClock(ANCHOR)
    engine = Engine(config=default_config(), clock=clock, storage=Storage(":memory:"), mode="replay")
    engine.arm()
    engine.start()
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=1))
    assert engine.machine == "ENTRY_WORKING"
    assert engine.portfolio.working.limit_ticks == 40
    assert engine.portfolio.working.recorded_ask_ticks == 50
    clock.advance(0.10)
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=2, long_bid=120, long_ask=124, short_bid=84, short_ask=84))
    assert engine.portfolio.position is None
    assert engine.portfolio.working is not None
    assert engine.portfolio.working.last_reason == "ACK_DELAY"
    clock.advance(0.10)
    engine.ingest(qualifying_vertical(clock.now_utc(), generation=3, long_bid=120, long_ask=124, short_bid=84, short_ask=84))
    assert engine.portfolio.position is not None
    assert engine.portfolio.position.entry_debit_ticks == 40
    assert engine.portfolio.position.initial_exit_ticks == 50


def test_optimistic_touch_is_disabled_and_uncalibrated_model_does_not_fill():
    syn = synthetic_from_ticks(121, 124, 75, 77)
    blocked = evaluate_fill(
        side="buy",
        limit_ticks=44,
        synthetic=syn,
        model="optimistic_touch",
        quote_generation=2,
        submit_generation=1,
        event_mono=1,
        submit_mono=0,
        ack_mono=0.15,
        optimistic_enabled=False,
        source="replay",
    )
    assert blocked.filled is False
    assert blocked.reason == "OPTIMISTIC_DISABLED"
    assert blocked.validated is False

    diagnostic = evaluate_fill(
        side="buy",
        limit_ticks=44,
        synthetic=syn,
        model="optimistic_touch",
        quote_generation=2,
        submit_generation=1,
        event_mono=1,
        submit_mono=0,
        ack_mono=0.15,
        optimistic_enabled=True,
        source="robinhood",
    )
    assert diagnostic.filled is True
    assert diagnostic.validated is False

    exploratory = evaluate_fill(
        side="buy",
        limit_ticks=44,
        synthetic=synthetic_from_ticks(120, 123, 79, 80),
        model="calibrated_passive_exploratory",
        quote_generation=2,
        submit_generation=1,
        event_mono=1,
        submit_mono=0,
        ack_mono=0.15,
        optimistic_enabled=False,
        source="robinhood",
    )
    assert exploratory.filled is False
    assert exploratory.reason == "NOT_CALIBRATED"
    assert exploratory.validated is False
    assert default_config().fill_model == "conservative_trade_through"
    assert default_config().optimistic_touch_enabled is False


def test_sell_does_not_fill_on_the_submit_snapshot():
    decision = evaluate_fill(
        side="sell",
        limit_ticks=49,
        synthetic=synthetic_from_ticks(130, 133, 75, 77),
        model="conservative_trade_through",
        quote_generation=4,
        submit_generation=4,
        event_mono=1,
        submit_mono=1,
        ack_mono=1.15,
        optimistic_enabled=False,
        source="replay",
    )
    assert decision.filled is False
    assert decision.reason == "SUBMIT_SNAPSHOT"
