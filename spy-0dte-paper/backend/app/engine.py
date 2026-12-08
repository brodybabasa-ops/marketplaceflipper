"""Single paper engine. It never calls a brokerage order route."""

from __future__ import annotations

import hashlib
import json
from collections import deque
from datetime import datetime, timezone

from app.calendar_nyse import et_date, session_for
from app.config import StrategyConfig
from app.execution import evaluate_fill
from app.market_data import leg_issue, skew_ms
from app.models import Decision, LegQuote, MarketSnapshot
from app.money import DISCLAIMER, cash_cents_to_str, net_pnl_cash_cents, premium_to_cash_cents
from app.portfolio import Portfolio, Position, WorkingOrder
from app.pricing import synthetic_bbo
from app.risk import conservative_unrealized, entries_blocked
from app.storage import Storage
from app.strategy import (
    CausalHistory,
    scan,
    select_for_execution,
    shadow_mean_reversion,
    spread_id,
)

RECORDING_BACKLOG_LIMIT = 50

SOURCE_FOR_MODE = {
    "demo": {"demo"},
    "replay": {"replay"},
    "live": {"robinhood"},
}


class EngineError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class Engine:
    def __init__(
        self,
        *,
        config: StrategyConfig,
        clock,
        storage: Storage,
        mode: str = "demo",
    ):
        if mode not in SOURCE_FOR_MODE:
            raise EngineError("BAD_MODE")
        self.config = config
        self.clock = clock
        self.storage = storage
        self.mode = mode
        self.run_state = "DISARMED"
        self.machine = "IDLE"
        self.portfolio = Portfolio(
            starting_cash_cents=config.starting_cash_cents,
            cash_cents=config.starting_cash_cents,
        )
        self.history = CausalHistory()
        self.last_scan_mono = -1e9
        self.cooldown_until = 0.0
        self.capture_valid = True
        self.data_sufficient = mode != "live"
        self.feed_connected = mode == "demo"
        self.auth_reason: str | None = "AUTH_REQUIRED" if mode == "live" else None
        self.disarm_reasons: list[str] = ["AUTH_REQUIRED"] if mode == "live" else []
        self.authorize_url: str | None = None
        self.quote_age_ms: int | None = None
        self.quotes_flowing = False
        self.last_underlying: dict | None = None
        self.resume_required = False
        self.halt_reason: str | None = None
        self.backlog = 0
        self.last_decisions: list[Decision] = []
        self.last_shadow: list[dict] = []
        self.last_snapshot: MarketSnapshot | None = None
        self.journal: deque[dict] = deque(maxlen=400)
        self.logs: deque[dict] = deque(maxlen=400)
        self._seq = 0
        self._fault_logged = False
        self._unresolved_logged = False
        self._hold_noted = False
        self._flatten_requested = False
        self._emergency = False
        self._manual_close = False
        self._flatten_noted = False
        self._storage_ok = True
        self._config_snapshot_id: int | None = None
        self._shadow_key: tuple = ()

    # --- controls ---------------------------------------------------------

    def arm(self) -> None:
        self._require_not_fault()
        if self.resume_required:
            raise EngineError("RESUME_REQUIRED")
        if self.run_state == "HALTED" or self.halt_reason:
            raise EngineError(self.halt_reason or "HALTED")
        if self.mode == "live" and not self.data_sufficient:
            raise EngineError("DATA_INSUFFICIENT")
        if self.run_state in ("RUNNING", "PAUSED", "STOPPING"):
            return
        self.run_state = "ARMED"
        self._journal("ARM", "armed for simulated paper")
        self._persist()

    def start(self) -> None:
        self._require_not_fault()
        if self.resume_required:
            raise EngineError("RESUME_REQUIRED")
        if self.run_state == "DISARMED":
            raise EngineError("DISARMED")
        if self.run_state == "HALTED" or self.halt_reason:
            raise EngineError(self.halt_reason or "HALTED")
        if self.mode == "live" and not self.data_sufficient:
            raise EngineError("DATA_INSUFFICIENT")
        self.run_state = "RUNNING"
        self._journal("START", "scanner may submit one paper combo")
        self._persist()

    def pause(self) -> None:
        if self.run_state == "RUNNING":
            self.run_state = "PAUSED"
            self._journal("PAUSE", "no new entries")
            self._persist()

    def resume(self) -> None:
        self._require_not_fault()
        if self.halt_reason or self.run_state == "HALTED":
            raise EngineError(self.halt_reason or "HALTED")
        if self.backlog > RECORDING_BACKLOG_LIMIT or not self.capture_valid:
            raise EngineError("CAPTURE_INVALID")
        if self.mode == "live" and not self.data_sufficient:
            raise EngineError("DATA_INSUFFICIENT")
        self.resume_required = False
        self.run_state = "RUNNING"
        self._journal("RESUME", "manual resume")
        self._persist()

    def stop(self) -> None:
        self._flatten_requested = True
        self.run_state = "STOPPING"
        self._journal("STOP", "cancel and flatten, then disarm")
        self._cancel_entry("STOP")
        self._submit_exit_from_last("STOP_FLATTEN")
        self._finish_if_flat()
        self._persist()

    def emergency_flatten(self) -> None:
        self._emergency = True
        self._flatten_requested = True
        self.run_state = "STOPPING"
        self._journal("EMERGENCY_FLATTEN", "paper flatten requested")
        self._cancel_entry("EMERGENCY")
        self._submit_exit_from_last("EMERGENCY_FLATTEN")
        self._finish_if_flat()
        self._persist()

    def cancel_order(self, order_id: str) -> None:
        working = self.portfolio.working
        if working is None or working.id != order_id:
            raise EngineError("NO_ORDER")
        if working.kind == "entry":
            self._cancel_entry("MANUAL_CANCEL")
        else:
            working.status = "cancel_pending"
            working.last_reason = "MANUAL_CANCEL"
            self.machine = "CANCEL_PENDING"
            self._journal("CANCEL_REQUESTED", "paper exit cancel", {"id": order_id})
        self._persist()

    def close_position(self) -> None:
        if self.portfolio.position is None:
            raise EngineError("NO_POSITION")
        self._manual_close = True
        self._flatten_requested = True
        self._journal("MANUAL_CLOSE", "paper close requested")
        self._submit_exit_from_last("MANUAL_CLOSE")
        self._persist()

    def update_config(self, new_config: StrategyConfig) -> None:
        if self.run_state in ("RUNNING", "STOPPING"):
            raise EngineError("PAUSE_REQUIRED")
        if self.portfolio.position is not None or self.portfolio.working is not None:
            raise EngineError("FLAT_REQUIRED")
        self.config = new_config
        self._journal("CONFIG", "config replaced while flat and not running")
        self._persist()

    def set_mode(self, mode: str) -> None:
        if mode not in SOURCE_FOR_MODE:
            raise EngineError("BAD_MODE")
        if self.run_state in ("RUNNING", "PAUSED", "STOPPING"):
            raise EngineError("PAUSE_REQUIRED")
        if not self.portfolio.flat():
            raise EngineError("FLAT_REQUIRED")
        self.mode = mode
        if mode == "live":
            self.data_sufficient = False
            self.quotes_flowing = False
            self.feed_connected = False
            if self.auth_reason is None:
                self.auth_reason = "AUTH_REQUIRED"
        else:
            self.data_sufficient = True
            self.auth_reason = None
            self.disarm_reasons = []
            self.authorize_url = None
        self._journal("MODE", mode)
        self._persist()

    def apply_capability(self, report: dict) -> None:
        sufficient = bool(report.get("data_sufficient"))
        reasons = list(report.get("reasons") or [])
        changed = sufficient != self.data_sufficient or reasons != self.disarm_reasons
        self.data_sufficient = sufficient
        self.disarm_reasons = reasons
        if changed:
            self._journal("CAPABILITY", "benchmark", {"ok": sufficient, "reasons": reasons})
        if not sufficient and self.mode == "live" and self.run_state == "RUNNING":
            self.run_state = "DISARMED"
        if changed:
            self._persist()

    def set_recording_backlog(self, depth: int) -> None:
        self.backlog = depth
        if depth > RECORDING_BACKLOG_LIMIT:
            self.capture_valid = False
            if self.run_state == "RUNNING":
                self.run_state = "PAUSED"
            self._journal("CAPTURE_INVALID", "recording backlog", {"depth": depth})
        elif not self.capture_valid and self.halt_reason is None:
            self.capture_valid = True
            self._journal("CAPTURE_RECOVERED", "backlog cleared; still paused until resume", {"depth": depth})
        self._persist()

    def on_feed_disconnect(self) -> None:
        self.feed_connected = False
        if self.mode == "live":
            self.data_sufficient = False
        realized_before = self.portfolio.realized_pnl_cents
        closed_before = len(self.portfolio.closed)
        if self.portfolio.working is not None and self.portfolio.working.kind == "entry":
            self._cancel_entry("FEED_DISCONNECT")
        if self.portfolio.position is not None:
            self.portfolio.position.price_uncertain = True
            self.portfolio.position.conservative_bid_ticks = None
        # No closing fill is created here.
        if len(self.portfolio.closed) != closed_before or self.portfolio.realized_pnl_cents != realized_before:
            self._fault("DISCONNECT_MANUFACTURED_FILL")
            return
        self._journal("FEED_DISCONNECT", "unfilled entry cancelled; open combo left price-uncertain")
        self._persist()

    # --- market -----------------------------------------------------------

    def ingest(self, snap: MarketSnapshot) -> None:
        if self.machine == "FAULT":
            return
        if snap.source not in SOURCE_FOR_MODE[self.mode]:
            self._journal("SOURCE_REJECTED", "quote source does not match mode", {"source": snap.source, "mode": self.mode})
            return
        if snap.label == "LIVE" and self.mode != "live":
            self._journal("SOURCE_REJECTED", "refusing a LIVE label outside live-data mode")
            return
        self.feed_connected = True
        self.last_snapshot = snap
        event_mono = self.clock.now_mono()
        now = self.clock.now_utc()
        self._record_quote(snap)
        self._mark(snap, now)
        self._process_working(snap, event_mono, now)
        self._mark(snap, now)
        self._maybe_exit(snap, now)
        self._maybe_scan(snap, now)
        self._check_flat_loss()
        self._check_invariants()
        self._persist()

    def tick(self) -> None:
        if self.machine == "FAULT":
            return
        now_mono = self.clock.now_mono()
        now = self.clock.now_utc()
        working = self.portfolio.working
        if working is not None and working.status == "cancel_pending":
            self._finalize_cancel()
        elif working is not None and working.kind == "entry":
            elapsed_ms = (now_mono - working.submitted_mono) * 1000
            if elapsed_ms >= self.config.entry_timeout_ms:
                self._cancel_entry("ENTRY_TIMEOUT")
        pos = self.portfolio.position
        if pos is not None and pos.status == "open" and pos.expiration < et_date(now):
            self._critical_unresolved()
            self._persist()
            return
        if pos is not None and pos.status == "open":
            held_ms = (now_mono - pos.opened_mono) * 1000
            session = session_for(now, self.config)
            passive_exit = working is not None and working.kind == "exit" and self.machine != "RISK_EXIT"
            if (working is None or passive_exit) and held_ms >= self.config.max_hold_ms and not self._hold_noted:
                self._hold_noted = True
                self._journal("MAX_HOLD_WAITING", "60-minute hold elapsed; exit waits for a fresh quote")
            if session.flatten_due(now):
                self._flatten_requested = True
                if not self._flatten_noted:
                    self._flatten_noted = True
                    self._journal("SESSION_FLATTEN_DUE", "flatten time reached; overnight is not allowed")
                if self.last_snapshot is not None and (working is None or passive_exit):
                    self._maybe_exit(self.last_snapshot, now)
        self._check_flat_loss()
        self._finish_if_flat()
        self._persist()

    # --- internals --------------------------------------------------------

    def _require_not_fault(self) -> None:
        if self.machine == "FAULT" or self.run_state == "FAULT":
            raise EngineError(self.halt_reason or "FAULT")

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def _journal(self, code: str, message: str, payload: dict | None = None) -> None:
        ts = self.clock.now_utc().isoformat()
        rec = {"ts": ts, "code": code, "message": message, "payload": payload or {}}
        self.journal.append(rec)
        self.logs.append({"ts": ts, "level": "info", "message": f"{code} {message}"})
        if not self._storage_ok:
            return
        try:
            self.storage.insert_journal(ts, code, message, rec["payload"])
            self.storage.insert_log(ts, "info", f"{code} {message}")
        except Exception:
            self._storage_ok = False
            self.capture_valid = False
            self._fault("STORAGE_FAULT")

    def note_feed(
        self,
        *,
        connected: bool,
        flowing: bool,
        reason: str | None,
        disarm: list[str] | None = None,
        age_ms: int | None = None,
        authorize_url: str | None = None,
    ) -> None:
        changed = self.auth_reason != reason or self.quotes_flowing != flowing
        self.feed_connected = connected
        self.quotes_flowing = flowing
        self.auth_reason = reason
        self.disarm_reasons = list(disarm or [])
        self.quote_age_ms = age_ms
        if flowing:
            self.authorize_url = None
        elif authorize_url is not None:
            self.authorize_url = authorize_url
        if changed and reason:
            self._journal("FEED", reason, {"flowing": flowing, "disarm": self.disarm_reasons})

    def _banner(self) -> str:
        if self.mode == "demo":
            base = "DEMO — SYNTHETIC DATA — SIMULATED PAPER"
        elif self.mode == "replay":
            base = "REPLAY — RECORDED EVENTS — SIMULATED PAPER"
        elif not self.quotes_flowing:
            reason = self.auth_reason or "NO_LIVE_QUOTES"
            base = f"DATA INSUFFICIENT — LIVE PAPER DISARMED — {reason}"
        else:
            base = "LIVE DATA — SIMULATED PAPER"
            if not self.data_sufficient:
                extra = ",".join(self.disarm_reasons) or "DATA_INSUFFICIENT"
                base += f" — ENTRIES DISARMED ({extra})"
        if self.config.optimistic_touch_enabled:
            base += " — OPTIMISTIC DIAGNOSTIC EXCLUDED FROM VALIDATED RESULTS"
        return base

    def _locate(self, snap: MarketSnapshot, wanted: str, now: datetime):
        for long_leg, short_leg, _width in _pairs(snap, self.config):
            sid = spread_id(long_leg.right, long_leg.strike_ticks, short_leg.strike_ticks, long_leg.expiration)
            if sid != wanted:
                continue
            for leg in (long_leg, short_leg):
                issue = leg_issue(leg, now=now, max_age_ms=self.config.quote_age_ms, require_size=False)
                if issue:
                    return None
            skew = skew_ms(long_leg, short_leg)
            if skew is None or skew > self.config.leg_skew_ms:
                return None
            return long_leg, short_leg, synthetic_bbo(long_leg, short_leg)
        return None

    def _mark(self, snap: MarketSnapshot, now: datetime) -> None:
        pos = self.portfolio.position
        if pos is None or pos.status != "open":
            return
        found = self._locate(snap, pos.spread_id, now)
        if found is None:
            pos.price_uncertain = True
            return
        _long, _short, syn = found
        pos.price_uncertain = False
        pos.conservative_bid_ticks = syn.bid_ticks
        pos.conservative_ask_ticks = syn.ask_ticks

    def _process_working(self, snap: MarketSnapshot, event_mono: float, now: datetime) -> None:
        order = self.portfolio.working
        if order is None or order.status != "working":
            return
        found = self._locate(snap, order.spread_id, now)
        if found is None:
            order.last_reason = "QUOTE_UNUSABLE"
            if self.portfolio.position is not None:
                self.portfolio.position.price_uncertain = True
            return
        _long, _short, syn = found
        decision = evaluate_fill(
            side=order.side,
            limit_ticks=order.limit_ticks,
            synthetic=syn,
            model=order.fill_model,
            quote_generation=snap.generation,
            submit_generation=order.submit_generation,
            event_mono=event_mono,
            submit_mono=order.submitted_mono,
            ack_mono=order.ack_mono,
            optimistic_enabled=self.config.optimistic_touch_enabled,
            source=snap.source,
        )
        order.last_reason = decision.reason
        if not decision.filled or decision.price_ticks is None:
            self._reprice_risk_exit(order, syn, snap, event_mono)
            return
        if order.kind == "entry":
            self._fill_entry(order, decision.price_ticks, decision.validated, now)
        else:
            self._fill_exit(order, decision.price_ticks, decision.validated, now)

    def _reprice_risk_exit(self, order: WorkingOrder, syn, snap: MarketSnapshot, event_mono: float) -> None:
        if order.kind != "exit" or self.machine != "RISK_EXIT":
            return
        if syn.bid_ticks <= 0 or syn.bid_ticks >= order.limit_ticks:
            return
        # Follow the visible bid. This snapshot cannot fill the new limit.
        order.limit_ticks = syn.bid_ticks
        order.submit_generation = snap.generation
        order.submitted_mono = event_mono
        order.ack_mono = event_mono + self.config.submit_ack_delay_ms / 1000
        order.rationale = f"{order.rationale}|REPRICE"
        order.last_reason = "REPRICE"
        self._journal("REPRICE", "risk exit limit moved to the visible bid", {"limit_ticks": order.limit_ticks})

    def _fill_entry(self, order: WorkingOrder, price_ticks: int, validated: bool, now: datetime) -> None:
        cost = premium_to_cash_cents(price_ticks, order.qty)
        fees = order.fees_cash_cents
        if self.portfolio.cash_cents < cost + fees:
            self._fault("CASH_UNDERFLOW")
            return
        self.portfolio.cash_cents -= cost + fees
        self.portfolio.reserved_cents = 0
        self.portfolio.trades += 1
        order.status = "filled"
        order.fill_price_ticks = price_ticks
        order.filled_at = now
        order.validated = bool(validated) and order.fill_model == "conservative_trade_through"
        pos = Position(
            id=self._next_id("pos"),
            spread_id=order.spread_id,
            right=order.right,
            long_instrument_id=order.long_instrument_id,
            short_instrument_id=order.short_instrument_id,
            long_strike_ticks=order.long_strike_ticks,
            short_strike_ticks=order.short_strike_ticks,
            expiration=order.expiration,
            qty=order.qty,
            entry_debit_ticks=price_ticks,
            fees_cash_cents=fees,
            opened_at=now,
            opened_mono=self.clock.now_mono(),
            entry_order_id=order.id,
            fill_model=order.fill_model,
            validated_entry=order.validated,
            initial_exit_ticks=order.recorded_ask_ticks,
        )
        self.portfolio.position = pos
        self.portfolio.working = None
        self.machine = "OPEN"
        self._hold_noted = False
        fingerprint = _fingerprint(self.config)
        try:
            self._config_snapshot_id = self.storage.insert_config_snapshot(
                self.config.config_version, fingerprint, self.config.model_dump()
            )
        except Exception:
            self._storage_ok = False
            self.capture_valid = False
        self._store_order(order)
        self._store_position(pos)
        self._journal(
            "ENTRY_FILL",
            "paper combo opened",
            {"price_ticks": price_ticks, "validated": order.validated, "model": order.fill_model, "config_version": self.config.config_version},
        )

    def _fill_exit(self, order: WorkingOrder, price_ticks: int, validated: bool, now: datetime) -> None:
        pos = self.portfolio.position
        if pos is None:
            self._fault("EXIT_WITHOUT_POSITION")
            return
        credit = premium_to_cash_cents(price_ticks, order.qty)
        self.portfolio.cash_cents += credit
        pnl = net_pnl_cash_cents(pos.entry_debit_ticks, price_ticks, pos.qty, pos.fees_cash_cents)
        self.portfolio.realized_pnl_cents += pnl
        if pnl < 0:
            self.portfolio.consecutive_losses += 1
        else:
            self.portfolio.consecutive_losses = 0
        order.status = "filled"
        order.fill_price_ticks = price_ticks
        order.filled_at = now
        order.validated = bool(validated) and order.fill_model == "conservative_trade_through"
        pos.status = "closed"
        pos.exit_credit_ticks = price_ticks
        pos.closed_at = now
        pos.net_pnl_cents = pnl
        pos.price_uncertain = False
        pos.validated_round_trip = bool(pos.validated_entry and order.validated)
        self.portfolio.closed.append(pos)
        self._store_order(order)
        self._store_position(pos)
        try:
            self.storage.insert_trade(
                {
                    "id": pos.id,
                    "config_snapshot_id": self._config_snapshot_id,
                    "config_version": self.config.config_version,
                    "opened_at": pos.opened_at.isoformat(),
                    "closed_at": now.isoformat(),
                    "entry_debit_ticks": pos.entry_debit_ticks,
                    "exit_credit_ticks": price_ticks,
                    "fees_cents": pos.fees_cash_cents,
                    "net_pnl_cents": pnl,
                    "fill_model": pos.fill_model,
                    "validated": pos.validated_round_trip,
                }
            )
        except Exception:
            self._storage_ok = False
            self.capture_valid = False
        self.portfolio.position = None
        self.portfolio.working = None
        self.cooldown_until = self.clock.now_mono() + self.config.cooldown_ms / 1000
        self._flatten_requested = False
        self._emergency = False
        self._manual_close = False
        self.machine = "FLAT"
        self._journal(
            "EXIT_FILL",
            "paper combo closed",
            {
                "price_ticks": price_ticks,
                "net_pnl_cents": pnl,
                "validated": pos.validated_round_trip,
                "model": order.fill_model,
            },
        )
        self._journal("FLAT", "combo inventory is flat")
        if self.portfolio.consecutive_losses >= self.config.max_consecutive_losses:
            self._mark_halt("MAX_CONSECUTIVE_LOSSES")
            self.machine = "HALTED"
        elif self.run_state == "STOPPING":
            self.run_state = "STOPPED"
            self.machine = "IDLE"
        elif self.run_state == "HALTED":
            self.machine = "HALTED"
        else:
            self.machine = "IDLE"
        self._check_flat_loss()

    def _maybe_exit(self, snap: MarketSnapshot, now: datetime) -> None:
        pos = self.portfolio.position
        if pos is None or pos.status != "open":
            return
        working = self.portfolio.working
        if working is not None and working.kind != "exit":
            return
        # A liquidation already working must not be reset on every quote.
        if working is not None and not working.rationale.startswith("INITIAL_EXIT_ASK"):
            return
        session = session_for(now, self.config)
        if pos.price_uncertain or pos.conservative_bid_ticks is None:
            if self._flatten_requested or session.flatten_due(now):
                self.machine = "RISK_EXIT"
                self._journal("EXIT_BLOCKED_NO_QUOTE", "no fresh combo bid; no closing fill was created")
            return
        bid = pos.conservative_bid_ticks
        reason = None
        limit = None
        state = "EXIT_WORKING"
        stop = self.config.stop_experiment_ticks
        if self._emergency:
            reason, limit, state = "EMERGENCY_FLATTEN", bid, "RISK_EXIT"
        elif self._manual_close:
            reason, limit, state = "MANUAL_CLOSE", bid, "RISK_EXIT"
        elif self._flatten_requested:
            reason, limit, state = "STOP_FLATTEN", bid, "RISK_EXIT"
        elif session.flatten_due(now):
            reason, limit, state = "SESSION_FLATTEN", bid, "RISK_EXIT"
        else:
            total = self._daily_total()
            held_ms = (self.clock.now_mono() - pos.opened_mono) * 1000
            if total is not None and total <= -self.config.max_daily_loss_cents:
                self._mark_halt("MAX_DAILY_LOSS")
                reason, limit, state = "MAX_DAILY_LOSS", bid, "RISK_EXIT"
            elif stop is not None and bid <= pos.entry_debit_ticks - stop:
                # Experiment only. The distance is not a calibrated default.
                reason, limit, state = "STOP_EXPERIMENT", bid, "RISK_EXIT"
            elif held_ms >= self.config.max_hold_ms:
                reason, limit, state = "MAX_HOLD", bid, "EXIT_WORKING"
            elif pos.initial_exit_ticks is not None:
                # The ask recorded when the entry was submitted. Not a lower price.
                reason, limit, state = "INITIAL_EXIT_ASK", pos.initial_exit_ticks, "EXIT_WORKING"
        if reason is None or limit is None:
            return
        if limit <= 0:
            self._journal("EXIT_BLOCKED_NO_QUOTE", "exit limit is not a positive credit")
            return
        if reason == "INITIAL_EXIT_ASK" and working is not None:
            return
        if working is not None:
            working.status = "cancelled"
            working.last_reason = "REPLACED"
            self._store_order(working)
            self.portfolio.working = None
            self._journal("EXIT_REPLACED", reason, {"id": working.id})
        self._submit_exit(pos, limit, reason, snap, state)

    def _submit_exit(self, pos: Position, limit: int, reason: str, snap: MarketSnapshot, state: str) -> None:
        delay = self.config.submit_ack_delay_ms / 1000
        now_mono = self.clock.now_mono()
        order = WorkingOrder(
            id=self._next_id("ord"),
            kind="exit",
            side="sell",
            limit_ticks=limit,
            qty=pos.qty,
            spread_id=pos.spread_id,
            right=pos.right,
            long_instrument_id=pos.long_instrument_id,
            short_instrument_id=pos.short_instrument_id,
            long_strike_ticks=pos.long_strike_ticks,
            short_strike_ticks=pos.short_strike_ticks,
            expiration=pos.expiration,
            fill_model=self.config.fill_model,
            status="working",
            submitted_mono=now_mono,
            ack_mono=now_mono + delay,
            submit_generation=snap.generation,
            submitted_at=self.clock.now_utc(),
            rationale=reason,
            quote_at_submit={"generation": snap.generation, "bid_ticks": pos.conservative_bid_ticks, "label": snap.label},
            fees_cash_cents=pos.fees_cash_cents,
        )
        self.portfolio.working = order
        self.portfolio.orders.append(order)
        self.machine = state
        self._store_order(order)
        payload = {"limit_ticks": limit, "model": order.fill_model, "label": snap.label}
        if reason == "STOP_EXPERIMENT":
            payload["calibrated"] = False
            payload["note"] = "Uncalibrated stop experiment. Not the default and not a fitted stop."
        if reason == "INITIAL_EXIT_ASK":
            payload["recorded_ask_ticks"] = pos.initial_exit_ticks
            payload["note"] = "Initial exit is the ask recorded at entry, or this same price if already higher is not required."
        self._journal("EXIT_SUBMIT", reason, payload)

    def _submit_exit_from_last(self, reason: str) -> None:
        if self.last_snapshot is None or self.portfolio.position is None:
            return
        working = self.portfolio.working
        if working is not None and not (
            working.kind == "exit" and working.rationale.startswith("INITIAL_EXIT_ASK")
        ):
            return
        self._mark(self.last_snapshot, self.clock.now_utc())
        saved_emergency = self._emergency
        saved_manual = self._manual_close
        saved_flat = self._flatten_requested
        if reason == "EMERGENCY_FLATTEN":
            self._emergency = True
        elif reason == "MANUAL_CLOSE":
            self._manual_close = True
        else:
            self._flatten_requested = True
        self._maybe_exit(self.last_snapshot, self.clock.now_utc())
        if reason not in ("EMERGENCY_FLATTEN", "MANUAL_CLOSE", "STOP_FLATTEN"):
            self._emergency = saved_emergency
            self._manual_close = saved_manual
            self._flatten_requested = saved_flat

    def _maybe_scan(self, snap: MarketSnapshot, now: datetime) -> None:
        session = session_for(now, self.config)
        expected = None if session.closed else session.session_date
        decisions = scan(snap, self.config, now, expected_expiration=expected)
        self.last_decisions = decisions
        block = self._entry_block(now)
        interval = self.config.scanner_interval_ms / 1000
        due = self.config.scanner_interval_ms == 0 or (self.clock.now_mono() - self.last_scan_mono) >= interval
        choice = None
        if due and block is None:
            choice = select_for_execution(decisions, self.config.variant, self.history)
            if choice is not None:
                self._submit_entry(choice, snap)
            self.last_scan_mono = self.clock.now_mono()
            self._store_candidates(decisions, choice)
        self.last_shadow = shadow_mean_reversion(decisions, self.history, self.config.variant)
        signaling = tuple(sorted(row["spread_id"] for row in self.last_shadow if row["signal"]))
        if signaling and signaling != self._shadow_key:
            self._shadow_key = signaling
            self._journal("SHADOW_MEAN_REVERSION", "signal logged, not executed", {"rows": len(signaling)})
        spy_mid = (snap.underlying.bid_ticks + snap.underlying.ask_ticks) // 2
        self.history.observe_spy(spy_mid)
        for decision in decisions:
            if decision.synthetic is not None:
                self.history.observe_spread(decision.spread_id, decision.synthetic.mid_times_two // 2)

    def _entry_block(self, now: datetime) -> str | None:
        session = session_for(now, self.config)
        return entries_blocked(
            config=self.config,
            portfolio=self.portfolio,
            run_state=self.run_state,
            capture_valid=self.capture_valid,
            data_sufficient=self.data_sufficient,
            mode=self.mode,
            resume_required=self.resume_required,
            cooldown_until=self.cooldown_until,
            now_mono=self.clock.now_mono(),
            in_entry_window=session.entry_allowed(now),
            halt_reason=self.halt_reason,
        )

    def _submit_entry(self, decision: Decision, snap: MarketSnapshot) -> None:
        if decision.limit_ticks is None or self.portfolio.position is not None or self.portfolio.working is not None:
            return
        if decision.probability_model != "NONE":
            self._fault("PROBABILITY_MODEL")
            return
        fees = self.config.round_trip_fees_cents
        reserve = premium_to_cash_cents(decision.limit_ticks, self.config.qty) + fees
        if self.portfolio.cash_cents < reserve:
            self._journal("INSUFFICIENT_CASH", "paper cash cannot reserve the combo")
            return
        delay = self.config.submit_ack_delay_ms / 1000
        now_mono = self.clock.now_mono()
        order = WorkingOrder(
            id=self._next_id("ord"),
            kind="entry",
            side="buy",
            limit_ticks=decision.limit_ticks,
            qty=self.config.qty,
            spread_id=decision.spread_id,
            right=decision.right,
            long_instrument_id=decision.long_instrument_id,
            short_instrument_id=decision.short_instrument_id,
            long_strike_ticks=decision.long_strike_ticks,
            short_strike_ticks=decision.short_strike_ticks,
            expiration=decision.expiration,
            fill_model=self.config.fill_model,
            status="working",
            submitted_mono=now_mono,
            ack_mono=now_mono + delay,
            submit_generation=snap.generation,
            submitted_at=self.clock.now_utc(),
            rationale=f"{self.config.variant}:{self.config.entry_style}",
            quote_at_submit={
                "generation": snap.generation,
                "synthetic_bid": None if decision.synthetic is None else decision.synthetic.bid_ticks,
                "recorded_ask": None if decision.synthetic is None else decision.synthetic.ask_ticks,
                "label": snap.label,
                "source": snap.source,
            },
            fees_cash_cents=fees,
            recorded_ask_ticks=None if decision.synthetic is None else decision.synthetic.ask_ticks,
        )
        self.portfolio.reserved_cents = reserve
        self.portfolio.working = order
        self.portfolio.orders.append(order)
        self.machine = "ENTRY_WORKING"
        self._store_order(order)
        self._journal(
            "ENTRY_SUBMIT",
            "paper combo working",
            {
                "limit_ticks": order.limit_ticks,
                "spread_id": order.spread_id,
                "model": order.fill_model,
                "label": snap.label,
                "reason": decision.reason,
            },
        )

    def _cancel_entry(self, reason: str) -> None:
        working = self.portfolio.working
        if working is None or working.kind != "entry" or working.status == "cancel_pending":
            return
        working.status = "cancel_pending"
        working.last_reason = reason
        self.machine = "CANCEL_PENDING"
        self._journal("CANCEL_PENDING", reason, {"id": working.id})

    def _finalize_cancel(self) -> None:
        order = self.portfolio.working
        if order is None or order.status != "cancel_pending":
            return
        order.status = "cancelled"
        self._store_order(order)
        kind = order.kind
        self.portfolio.working = None
        if kind == "entry":
            self.portfolio.reserved_cents = 0
            self.cooldown_until = self.clock.now_mono() + self.config.cooldown_ms / 1000
            self.machine = "HALTED" if self.run_state == "HALTED" else "IDLE"
        else:
            self.machine = "OPEN" if self.portfolio.position is not None else "IDLE"
        self._journal("CANCELLED", f"{kind} cancelled", {"id": order.id, "reason": order.last_reason})
        self._finish_if_flat()

    def _finish_if_flat(self) -> None:
        if self.run_state == "STOPPING" and self.portfolio.flat() and (
            self.portfolio.working is None
        ):
            self.run_state = "STOPPED"
            self.machine = "IDLE"
            self._journal("STOPPED", "flat and disarmed from trading")

    def _mark_halt(self, reason: str) -> None:
        if self.halt_reason == reason and self.run_state == "HALTED":
            return
        self.halt_reason = reason
        self.run_state = "HALTED"
        self._journal("HALTED", reason)
        try:
            self.storage.insert_risk(self.clock.now_utc().isoformat(), reason, reason)
        except Exception:
            self._storage_ok = False
            self.capture_valid = False

    def _check_flat_loss(self) -> None:
        if self.portfolio.position is not None:
            total = self._daily_total()
            if total is not None and total <= -self.config.max_daily_loss_cents and self.halt_reason is None:
                self._mark_halt("MAX_DAILY_LOSS")
                if self.portfolio.working is None and self.last_snapshot is not None:
                    self._maybe_exit(self.last_snapshot, self.clock.now_utc())
            return
        total = self.portfolio.realized_pnl_cents
        if total <= -self.config.max_daily_loss_cents and self.halt_reason is None:
            self._mark_halt("MAX_DAILY_LOSS")
            self.machine = "HALTED"

    def _daily_total(self) -> int | None:
        unrealized = conservative_unrealized(self.config, self.portfolio)
        if unrealized is None:
            return None
        return self.portfolio.realized_pnl_cents + unrealized

    def _critical_unresolved(self) -> None:
        if self._unresolved_logged:
            return
        self._unresolved_logged = True
        self.machine = "FAULT"
        self.run_state = "FAULT"
        self.halt_reason = "CRITICAL_UNRESOLVED_0DTE"
        # The combo stays open. This is not a close and it does not book P&L.
        self._journal(
            "CRITICAL_UNRESOLVED_0DTE",
            "expired 0DTE combo is still open; not booked as a close",
        )

    def _fault(self, reason: str) -> None:
        self.machine = "FAULT"
        self.run_state = "FAULT"
        self.halt_reason = reason
        if not self._fault_logged:
            self._fault_logged = True
            self.journal.append(
                {
                    "ts": self.clock.now_utc().isoformat(),
                    "code": "FAULT",
                    "message": reason,
                    "payload": {},
                }
            )

    def _check_invariants(self) -> None:
        pos = self.portfolio.position
        working = self.portfolio.working
        if self.config.compound or self.config.qty != 1 or self.config.symbol != "SPY":
            self._fault("CONFIG_INVARIANT")
            return
        if pos is not None and working is not None and working.kind != "exit":
            self._fault("NAKED_OR_DOUBLE")
            return
        if pos is not None and (not pos.long_instrument_id or not pos.short_instrument_id):
            self._fault("NAKED_LEG")
            return
        if working is not None and working.qty != 1:
            self._fault("QTY")

    def _record_quote(self, snap: MarketSnapshot) -> None:
        if not self._storage_ok:
            return
        try:
            self.storage.insert_quote(
                snap.generation,
                snap.source,
                snap.label,
                snap.underlying.source_time.isoformat() if snap.underlying.source_time else None,
                snap.receipt_time.isoformat(),
                {
                    "symbol": snap.underlying.symbol,
                    "bid_ticks": snap.underlying.bid_ticks,
                    "ask_ticks": snap.underlying.ask_ticks,
                    "legs": len(snap.legs),
                },
            )
        except Exception:
            self._storage_ok = False
            self.capture_valid = False

    def _store_order(self, order: WorkingOrder) -> None:
        if not self._storage_ok:
            return
        try:
            self.storage.upsert_order(_order_dict(order))
        except Exception:
            self._storage_ok = False
            self.capture_valid = False

    def _store_position(self, pos: Position) -> None:
        if not self._storage_ok:
            return
        try:
            self.storage.upsert_position(_position_dict(pos))
        except Exception:
            self._storage_ok = False
            self.capture_valid = False

    def _store_candidates(self, decisions: list[Decision], choice: Decision | None) -> None:
        if not self._storage_ok:
            return
        ts = self.clock.now_utc().isoformat()
        try:
            if choice is not None:
                self.storage.insert_candidate(ts, "accept", choice.reason, self.config.variant, True, choice.as_dict())
            elif decisions:
                top = decisions[0]
                self.storage.insert_candidate(ts, "reject" if not top.accepted else "skip", top.reason, self.config.variant, False, top.as_dict())
        except Exception:
            self._storage_ok = False
            self.capture_valid = False

    def _persist(self) -> None:
        if not self._storage_ok:
            return
        try:
            self.storage.save_engine_state(self.export_state())
        except Exception:
            self._storage_ok = False
            self.capture_valid = False

    def export_state(self) -> dict:
        pos = self.portfolio.position
        working = self.portfolio.working
        return {
            "mode": self.mode,
            "run_state": self.run_state,
            "machine": self.machine,
            "resume_required": self.resume_required,
            "capture_valid": self.capture_valid,
            "data_sufficient": self.data_sufficient,
            "banner": self._banner(),
            "halt_reason": self.halt_reason,
            "cash_cents": self.portfolio.cash_cents,
            "reserved_cents": self.portfolio.reserved_cents,
            "realized_pnl_cents": self.portfolio.realized_pnl_cents,
            "consecutive_losses": self.portfolio.consecutive_losses,
            "trades": self.portfolio.trades,
            "seq": self._seq,
            "config": self.config.model_dump(),
            "position": None if pos is None else _position_dict(pos),
            "working": None if working is None else _order_dict(working),
            "flatten_requested": self._flatten_requested,
        }

    def restore(self) -> None:
        data = self.storage.load_engine_state()
        if not data:
            return
        self._apply_restored(data)

    def _apply_restored(self, data: dict) -> None:
        self.portfolio.cash_cents = int(data["cash_cents"])
        self.portfolio.realized_pnl_cents = int(data["realized_pnl_cents"])
        self.portfolio.consecutive_losses = int(data["consecutive_losses"])
        self.portfolio.trades = int(data["trades"])
        self.portfolio.reserved_cents = 0
        self._seq = int(data.get("seq") or 0)
        self.config = StrategyConfig.model_validate(data["config"])
        self.mode = data["mode"]
        had_entry = False
        working = data.get("working")
        if working and working.get("kind") == "entry":
            had_entry = True
        if data.get("position"):
            self.portfolio.position = _position_from(data["position"])
            self.portfolio.position.price_uncertain = True
            self.portfolio.position.conservative_bid_ticks = None
        self.portfolio.working = None
        self.resume_required = True
        self.run_state = "DISARMED"
        self.machine = "RECONCILING"
        now = self.clock.now_utc()
        pos = self.portfolio.position
        if pos is not None and pos.expiration < et_date(now):
            self._critical_unresolved()
            return
        if pos is not None:
            self.machine = "OPEN"
            self._journal("RESTART_POSITION_UNCERTAIN", "open combo restored; price uncertain until a fresh quote")
        else:
            self.machine = "IDLE"
        if had_entry:
            self._journal("RESTART_CANCELLED_ENTRY", "unfilled entry was not restored and was not filled")
        self._journal("RESTART", "manual resume required")

    # --- views ------------------------------------------------------------

    def performance_view(self) -> dict:
        unrealized = conservative_unrealized(self.config, self.portfolio)
        if unrealized is None:
            unrealized_text = "uncertain"
            daily = None
        else:
            unrealized_text = cash_cents_to_str(unrealized)
            daily = self.portfolio.realized_pnl_cents + unrealized
        positives = sum(1 for p in self.portfolio.closed if (p.net_pnl_cents or 0) > 0)
        negatives = sum(1 for p in self.portfolio.closed if (p.net_pnl_cents or 0) < 0)
        return {
            "starting_cash": cash_cents_to_str(self.portfolio.starting_cash_cents),
            "cash": cash_cents_to_str(self.portfolio.cash_cents),
            "reserved": cash_cents_to_str(self.portfolio.reserved_cents),
            "realized_pnl": cash_cents_to_str(self.portfolio.realized_pnl_cents),
            "unrealized_pnl": unrealized_text,
            "daily_pnl": None if daily is None else cash_cents_to_str(daily),
            "trades": self.portfolio.trades,
            "consecutive_losses": self.portfolio.consecutive_losses,
            "positive_accounting_outcomes": positives,
            "negative_accounting_outcomes": negatives,
            "validated_round_trips": sum(1 for p in self.portfolio.closed if p.validated_round_trip),
            "profitability_claim": False,
            "disclaimer": DISCLAIMER,
        }

    def snapshot_view(self) -> dict:
        now = self.clock.now_utc()
        session = session_for(now, self.config)
        pos = self.portfolio.position
        working = self.portfolio.working
        return {
            "disclaimer": DISCLAIMER,
            "banner": self._banner(),
            "mode": self.mode,
            "run_state": self.run_state,
            "machine": self.machine,
            "halt_reason": self.halt_reason,
            "resume_required": self.resume_required,
            "capture_valid": self.capture_valid,
            "data_sufficient": self.data_sufficient,
            "feed_connected": self.feed_connected,
            "entry_block": self._entry_block(now),
            "clock_utc": now.isoformat(),
            "clock_label": "DEMO SESSION CLOCK — NOT EXCHANGE TIME" if self.mode == "demo" else "WALL CLOCK",
            "feed": {
                "source": "demo" if self.mode == "demo" else ("replay" if self.mode == "replay" else "robinhood"),
                "quotes_flowing": self.quotes_flowing,
                "auth_reason": self.auth_reason,
                "disarm_reasons": list(self.disarm_reasons),
                "quote_age_ms": self.quote_age_ms,
                "authorize_url": self.authorize_url,
                "underlying": self.last_underlying,
                "profitability_claim": False,
            },
            "session": {
                "date": None if session.session_date is None else session.session_date.isoformat(),
                "closed": session.closed,
                "reason": session.reason,
                "entry_allowed": session.entry_allowed(now),
                "flatten_due": session.flatten_due(now),
                "last_entry_at": None if session.last_entry_at is None else session.last_entry_at.isoformat(),
                "flatten_at": None if session.flatten_at is None else session.flatten_at.isoformat(),
            },
            "performance": self.performance_view(),
            # Eleven strikes inside ±$5 make 55 call pairs and 55 put pairs.
            "scanner": [d.as_dict() for d in self.last_decisions[:120]],
            "shadow": self.last_shadow,
            "orders": [] if working is None else [_order_dict(working)],
            "recent_orders": [_order_dict(o) for o in self.portfolio.orders[-20:]],
            "position": None if pos is None else _position_dict(pos),
            "config": self.config.model_dump(),
            "logs": list(self.logs)[-80:],
        }


def _pairs(snap: MarketSnapshot, config: StrategyConfig):
    from app.strategy import iter_verticals

    return iter_verticals(snap, config)


def _fingerprint(config: StrategyConfig) -> str:
    raw = json.dumps(config.model_dump(), sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _order_dict(order: WorkingOrder) -> dict:
    return {
        "id": order.id,
        "kind": order.kind,
        "side": order.side,
        "limit_ticks": order.limit_ticks,
        "qty": order.qty,
        "spread_id": order.spread_id,
        "status": order.status,
        "fill_model": order.fill_model,
        "submitted_at": order.submitted_at.isoformat(),
        "filled_at": None if order.filled_at is None else order.filled_at.isoformat(),
        "fill_price_ticks": order.fill_price_ticks,
        "rationale": order.rationale,
        "last_reason": order.last_reason,
        "fees_cents": order.fees_cash_cents,
        "validated": order.validated,
        "recorded_ask_ticks": order.recorded_ask_ticks,
        "quote": order.quote_at_submit,
        "legs": [order.long_instrument_id, order.short_instrument_id],
    }


def _position_dict(pos: Position) -> dict:
    return {
        "id": pos.id,
        "status": pos.status,
        "qty": pos.qty,
        "spread_id": pos.spread_id,
        "right": pos.right,
        "long_instrument_id": pos.long_instrument_id,
        "short_instrument_id": pos.short_instrument_id,
        "long_strike_ticks": pos.long_strike_ticks,
        "short_strike_ticks": pos.short_strike_ticks,
        "expiration": pos.expiration.isoformat(),
        "entry_debit_ticks": pos.entry_debit_ticks,
        "initial_exit_ticks": pos.initial_exit_ticks,
        "exit_credit_ticks": pos.exit_credit_ticks,
        "fees_cents": pos.fees_cash_cents,
        "net_pnl_cents": pos.net_pnl_cents,
        "opened_at": pos.opened_at.isoformat(),
        "closed_at": None if pos.closed_at is None else pos.closed_at.isoformat(),
        "price_uncertain": pos.price_uncertain,
        "conservative_bid_ticks": pos.conservative_bid_ticks,
        "validated": pos.validated_round_trip,
        "fill_model": pos.fill_model,
    }


def _position_from(data: dict) -> Position:
    from datetime import date

    opened = datetime.fromisoformat(data["opened_at"])
    if opened.tzinfo is None:
        opened = opened.replace(tzinfo=timezone.utc)
    return Position(
        id=data["id"],
        spread_id=data["spread_id"],
        right=data["right"],
        long_instrument_id=data["long_instrument_id"],
        short_instrument_id=data["short_instrument_id"],
        long_strike_ticks=int(data["long_strike_ticks"]),
        short_strike_ticks=int(data["short_strike_ticks"]),
        expiration=date.fromisoformat(data["expiration"]),
        qty=int(data["qty"]),
        entry_debit_ticks=int(data["entry_debit_ticks"]),
        fees_cash_cents=int(data["fees_cents"]),
        opened_at=opened,
        opened_mono=0.0,
        entry_order_id=data["id"],
        fill_model=data.get("fill_model") or "conservative_trade_through",
        validated_entry=False,
        initial_exit_ticks=None if data.get("initial_exit_ticks") is None else int(data["initial_exit_ticks"]),
        price_uncertain=True,
        status=data.get("status") or "open",
    )
