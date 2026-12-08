"""SQLite WAL storage. UTC timestamps. The writer is the engine thread."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

MIGRATIONS: list[str] = [
    """
    CREATE TABLE schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL
    );
    CREATE TABLE config_snapshots (
        id INTEGER PRIMARY KEY,
        version TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE engine_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        mode TEXT NOT NULL,
        run_state TEXT NOT NULL,
        machine_state TEXT NOT NULL,
        resume_required INTEGER NOT NULL,
        capture_valid INTEGER NOT NULL,
        data_sufficient INTEGER NOT NULL,
        banner TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        state_json TEXT NOT NULL
    );
    CREATE TABLE quotes (
        id INTEGER PRIMARY KEY,
        generation INTEGER NOT NULL,
        source TEXT NOT NULL,
        label TEXT NOT NULL,
        source_time TEXT,
        receipt_time TEXT NOT NULL,
        payload_json TEXT NOT NULL
    );
    CREATE TABLE candidates (
        id INTEGER PRIMARY KEY,
        ts TEXT NOT NULL,
        decision TEXT NOT NULL,
        reason_code TEXT NOT NULL,
        variant TEXT NOT NULL,
        selected INTEGER NOT NULL,
        payload_json TEXT NOT NULL
    );
    CREATE TABLE orders (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        side TEXT NOT NULL,
        limit_ticks INTEGER NOT NULL,
        qty INTEGER NOT NULL,
        status TEXT NOT NULL,
        fill_model TEXT NOT NULL,
        submitted_at TEXT,
        filled_at TEXT,
        fill_price_ticks INTEGER,
        rationale TEXT,
        quote_json TEXT,
        fees_cents INTEGER,
        validated INTEGER NOT NULL,
        payload_json TEXT NOT NULL
    );
    CREATE TABLE positions (
        id TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        qty INTEGER NOT NULL,
        entry_debit_ticks INTEGER,
        exit_credit_ticks INTEGER,
        fees_cents INTEGER,
        net_pnl_cents INTEGER,
        opened_at TEXT,
        closed_at TEXT,
        price_uncertain INTEGER NOT NULL,
        validated INTEGER NOT NULL,
        payload_json TEXT NOT NULL
    );
    CREATE TABLE journal (
        id INTEGER PRIMARY KEY,
        ts TEXT NOT NULL,
        event_type TEXT NOT NULL,
        message TEXT NOT NULL,
        payload_json TEXT NOT NULL
    );
    CREATE TABLE risk_events (
        id INTEGER PRIMARY KEY,
        ts TEXT NOT NULL,
        code TEXT NOT NULL,
        detail TEXT NOT NULL
    );
    CREATE TABLE logs (
        id INTEGER PRIMARY KEY,
        ts TEXT NOT NULL,
        level TEXT NOT NULL,
        message TEXT NOT NULL
    );
    CREATE TABLE replay_events (
        id INTEGER PRIMARY KEY,
        seq INTEGER NOT NULL,
        ts TEXT NOT NULL,
        source_label TEXT NOT NULL,
        event_json TEXT NOT NULL
    );
    CREATE TABLE trades (
        id TEXT PRIMARY KEY,
        config_snapshot_id INTEGER,
        config_version TEXT NOT NULL,
        opened_at TEXT,
        closed_at TEXT,
        entry_debit_ticks INTEGER NOT NULL,
        exit_credit_ticks INTEGER,
        fees_cents INTEGER NOT NULL,
        net_pnl_cents INTEGER,
        fill_model TEXT NOT NULL,
        validated INTEGER NOT NULL,
        payload_json TEXT NOT NULL
    );
    """,
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Storage:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    def _migrate(self) -> None:
        current = 0
        row = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        if row:
            got = self.conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
            current = int(got[0] or 0)
        for index, sql in enumerate(MIGRATIONS, start=1):
            if index <= current:
                continue
            self.conn.executescript(sql)
            self.conn.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (index, _utc_now()),
            )
        self.conn.commit()

    def insert_journal(self, ts: str, event_type: str, message: str, payload: dict) -> None:
        self.conn.execute(
            "INSERT INTO journal(ts, event_type, message, payload_json) VALUES (?, ?, ?, ?)",
            (ts, event_type, message, json.dumps(payload, default=str)),
        )
        self.conn.commit()

    def insert_log(self, ts: str, level: str, message: str) -> None:
        self.conn.execute(
            "INSERT INTO logs(ts, level, message) VALUES (?, ?, ?)",
            (ts, level, message),
        )
        self.conn.commit()

    def insert_risk(self, ts: str, code: str, detail: str) -> None:
        self.conn.execute(
            "INSERT INTO risk_events(ts, code, detail) VALUES (?, ?, ?)",
            (ts, code, detail),
        )
        self.conn.commit()

    def insert_candidate(self, ts: str, decision: str, reason: str, variant: str, selected: bool, payload: dict) -> None:
        self.conn.execute(
            """INSERT INTO candidates(ts, decision, reason_code, variant, selected, payload_json)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (ts, decision, reason, variant, 1 if selected else 0, json.dumps(payload, default=str)),
        )
        self.conn.commit()

    def insert_quote(self, generation: int, source: str, label: str, source_time: str | None, receipt_time: str, payload: dict) -> None:
        self.conn.execute(
            """INSERT INTO quotes(generation, source, label, source_time, receipt_time, payload_json)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (generation, source, label, source_time, receipt_time, json.dumps(payload, default=str)),
        )
        self.conn.commit()

    def upsert_order(self, order: dict) -> None:
        self.conn.execute(
            """INSERT INTO orders(
                   id, kind, side, limit_ticks, qty, status, fill_model, submitted_at,
                   filled_at, fill_price_ticks, rationale, quote_json, fees_cents, validated, payload_json
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                   status=excluded.status,
                   filled_at=excluded.filled_at,
                   fill_price_ticks=excluded.fill_price_ticks,
                   rationale=excluded.rationale,
                   validated=excluded.validated,
                   payload_json=excluded.payload_json
            """,
            (
                order["id"],
                order["kind"],
                order["side"],
                order["limit_ticks"],
                order["qty"],
                order["status"],
                order["fill_model"],
                order.get("submitted_at"),
                order.get("filled_at"),
                order.get("fill_price_ticks"),
                order.get("rationale"),
                json.dumps(order.get("quote") or {}, default=str),
                order.get("fees_cents"),
                1 if order.get("validated") else 0,
                json.dumps(order, default=str),
            ),
        )
        self.conn.commit()

    def upsert_position(self, position: dict) -> None:
        self.conn.execute(
            """INSERT INTO positions(
                   id, status, qty, entry_debit_ticks, exit_credit_ticks, fees_cents,
                   net_pnl_cents, opened_at, closed_at, price_uncertain, validated, payload_json
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                   status=excluded.status,
                   exit_credit_ticks=excluded.exit_credit_ticks,
                   net_pnl_cents=excluded.net_pnl_cents,
                   closed_at=excluded.closed_at,
                   price_uncertain=excluded.price_uncertain,
                   validated=excluded.validated,
                   payload_json=excluded.payload_json
            """,
            (
                position["id"],
                position["status"],
                position["qty"],
                position.get("entry_debit_ticks"),
                position.get("exit_credit_ticks"),
                position.get("fees_cents"),
                position.get("net_pnl_cents"),
                position.get("opened_at"),
                position.get("closed_at"),
                1 if position.get("price_uncertain") else 0,
                1 if position.get("validated") else 0,
                json.dumps(position, default=str),
            ),
        )
        self.conn.commit()

    def insert_trade(self, trade: dict) -> None:
        self.conn.execute(
            """INSERT INTO trades(
                   id, config_snapshot_id, config_version, opened_at, closed_at,
                   entry_debit_ticks, exit_credit_ticks, fees_cents, net_pnl_cents,
                   fill_model, validated, payload_json
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                   closed_at=excluded.closed_at,
                   exit_credit_ticks=excluded.exit_credit_ticks,
                   net_pnl_cents=excluded.net_pnl_cents,
                   validated=excluded.validated,
                   payload_json=excluded.payload_json
            """,
            (
                trade["id"],
                trade.get("config_snapshot_id"),
                trade["config_version"],
                trade.get("opened_at"),
                trade.get("closed_at"),
                trade["entry_debit_ticks"],
                trade.get("exit_credit_ticks"),
                trade["fees_cents"],
                trade.get("net_pnl_cents"),
                trade["fill_model"],
                1 if trade.get("validated") else 0,
                json.dumps(trade, default=str),
            ),
        )
        self.conn.commit()

    def insert_config_snapshot(self, version: str, fingerprint: str, payload: dict) -> int:
        cur = self.conn.execute(
            """INSERT INTO config_snapshots(version, fingerprint, payload_json, created_at)
               VALUES (?, ?, ?, ?)""",
            (version, fingerprint, json.dumps(payload, sort_keys=True), _utc_now()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def save_engine_state(self, state: dict) -> None:
        self.conn.execute(
            """INSERT INTO engine_state(
                   id, mode, run_state, machine_state, resume_required, capture_valid,
                   data_sufficient, banner, updated_at, state_json
               ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                   mode=excluded.mode,
                   run_state=excluded.run_state,
                   machine_state=excluded.machine_state,
                   resume_required=excluded.resume_required,
                   capture_valid=excluded.capture_valid,
                   data_sufficient=excluded.data_sufficient,
                   banner=excluded.banner,
                   updated_at=excluded.updated_at,
                   state_json=excluded.state_json
            """,
            (
                state["mode"],
                state["run_state"],
                state["machine"],
                1 if state["resume_required"] else 0,
                1 if state["capture_valid"] else 0,
                1 if state["data_sufficient"] else 0,
                state["banner"],
                _utc_now(),
                json.dumps(state, default=str),
            ),
        )
        self.conn.commit()

    def load_engine_state(self) -> dict | None:
        row = self.conn.execute("SELECT state_json FROM engine_state WHERE id=1").fetchone()
        if row is None:
            return None
        return json.loads(row["state_json"])

    def journal_rows(self, limit: int = 200) -> list[dict]:
        rows = self.conn.execute(
            "SELECT ts, event_type, message, payload_json FROM journal ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        out = []
        for row in rows:
            out.append(
                {
                    "ts": row["ts"],
                    "code": row["event_type"],
                    "message": row["message"],
                    "payload": json.loads(row["payload_json"]),
                }
            )
        return list(reversed(out))

    def log_rows(self, limit: int = 200) -> list[dict]:
        rows = self.conn.execute(
            "SELECT ts, level, message FROM logs ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [{"ts": r["ts"], "level": r["level"], "message": r["message"]} for r in reversed(rows)]

    def close(self) -> None:
        self.conn.close()
