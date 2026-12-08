import { useEffect, useState } from "react";
import {
  bootstrap,
  cancelOrder,
  closePosition,
  connectSocket,
  control,
  loadJournal,
  loadSnapshot,
  runReference,
  saveConfig,
  setMode,
  startSignIn,
  type Snapshot,
} from "./api";

const TABS = ["Performance", "Scanner", "Orders", "Journal", "Settings", "Research", "Logs"] as const;
type Tab = (typeof TABS)[number];

export function App() {
  const [snap, setSnap] = useState<Snapshot | null>(null);
  const [tab, setTab] = useState<Tab>("Scanner");
  const [error, setError] = useState("");
  const [journal, setJournal] = useState<Array<Record<string, unknown>>>([]);
  const [research, setResearch] = useState<Record<string, unknown> | null>(null);
  const [entryStyle, setEntryStyle] = useState("bid_plus_one_tick");
  const [stopText, setStopText] = useState("");
  const [saved, setSaved] = useState("");

  useEffect(() => {
    let socket: WebSocket | null = null;
    bootstrap()
      .then(loadSnapshot)
      .then((first) => {
        setSnap(first);
        setEntryStyle(String(first.config.entry_style ?? "bid_plus_one_tick"));
        const stop = first.config.stop_experiment_ticks;
        setStopText(stop == null ? "" : String(stop));
        socket = connectSocket(setSnap);
      })
      .catch((err: unknown) => setError(err instanceof Error ? err.message : "failed to load"));
    const poll = window.setInterval(() => {
      loadSnapshot().then(setSnap).catch(() => undefined);
    }, 1000);
    return () => {
      window.clearInterval(poll);
      socket?.close();
    };
  }, []);

  async function act(action: string) {
    setError("");
    try {
      setSnap(await control(action));
    } catch (err) {
      setError(err instanceof Error ? err.message : "control failed");
    }
  }

  async function onSave() {
    if (!snap) return;
    const stop = stopText.trim() === "" ? null : Number(stopText);
    const next = { ...snap.config, entry_style: entryStyle, stop_experiment_ticks: stop };
    setError("");
    setSaved("");
    try {
      setSnap(await saveConfig(next));
      setSaved("Saved. The paper engine is using this config.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "config rejected");
    }
  }

  if (!snap) {
    return <p className="header">{error || "Connecting to the paper engine…"}</p>;
  }

  const paused = snap.run_state === "PAUSED" || snap.run_state === "DISARMED" || snap.run_state === "STOPPED" || snap.run_state === "ARMED";

  return (
    <div className="app">
      <div className="banner">{snap.banner}</div>
      <header className="header">
        <div>
          <h1>SPY 0DTE debit verticals</h1>
          <p className="meta">
            {snap.clock_label} {snap.clock_utc} · {snap.run_state} / {snap.machine}
            {snap.entry_block ? ` · entries ${snap.entry_block}` : ""}
            {snap.halt_reason ? ` · ${snap.halt_reason}` : ""}
          </p>
          <p className="note">{snap.disclaimer} Profitability claim: false.</p>
          <FeedLine snap={snap} onError={setError} onSnap={setSnap} />
        </div>
        <div className="controls">
          <button onClick={() => act("arm")}>Arm</button>
          <button onClick={() => act("start")}>Start</button>
          <button onClick={() => act("pause")}>Pause</button>
          <button onClick={() => act("resume")}>Resume</button>
          <button onClick={() => act("stop")}>Stop</button>
          <button onClick={() => act("emergency-flatten")}>Emergency flatten</button>
        </div>
      </header>
      {error ? <p className="header warn">{error}</p> : null}
      <nav className="tabs">
        {TABS.map((name) => (
          <button key={name} aria-pressed={tab === name} onClick={() => setTab(name)}>
            {name}
          </button>
        ))}
      </nav>
      <main>
        {tab === "Performance" ? <Performance snap={snap} /> : null}
        {tab === "Scanner" ? <Scanner snap={snap} /> : null}
        {tab === "Orders" ? (
          <Orders
            snap={snap}
            onCancel={async (id) => setSnap(await cancelOrder(id))}
            onClose={async () => setSnap(await closePosition())}
          />
        ) : null}
        {tab === "Journal" ? (
          <Journal
            banner={snap.banner}
            rows={journal}
            onLoad={async () => setJournal((await loadJournal()).rows)}
          />
        ) : null}
        {tab === "Settings" ? (
          <Settings
            snap={snap}
            paused={paused}
            entryStyle={entryStyle}
            stopText={stopText}
            onStyle={setEntryStyle}
            onStop={setStopText}
            onSave={onSave}
            saved={saved}
          />
        ) : null}
        {tab === "Research" ? (
          <Research
            banner={snap.banner}
            data={research}
            onRun={async () => setResearch(await runReference())}
          />
        ) : null}
        {tab === "Logs" ? <Logs snap={snap} /> : null}
      </main>
    </div>
  );
}

function FeedLine({
  snap,
  onError,
  onSnap,
}: {
  snap: Snapshot;
  onError: (message: string) => void;
  onSnap: (snap: Snapshot) => void;
}) {
  const feed = snap.feed;
  const age = feed?.quote_age_ms;
  const ageText = age == null ? "no quote yet" : `quote age ${age} ms`;
  const underlying = feed?.underlying;
  const book = underlying ? `SPY ${(underlying.bid_ticks / 100).toFixed(2)} / ${(underlying.ask_ticks / 100).toFixed(2)}` : "SPY quote pending";
  const reason = feed?.quotes_flowing
    ? feed.disarm_reasons.join(", ") || "entries allowed when the session and quotes pass"
    : feed?.auth_reason || "AUTH_REQUIRED";
  return (
    <p className={feed?.quotes_flowing ? "ok" : "warn"}>
      {book}. {ageText}. {reason}. Orders stay virtual paper combos.
      {feed?.authorize_url ? (
        <>
          {" "}
          <a href={feed.authorize_url}>Sign in with Robinhood</a>
        </>
      ) : null}{" "}
      <button
        onClick={async () => {
          onError("");
          try {
            const next = await setMode(snap.mode === "demo" ? "live" : "demo");
            onSnap(next);
          } catch (err) {
            onError(err instanceof Error ? err.message : "mode rejected");
          }
        }}
      >
        {snap.mode === "demo" ? "Use live Robinhood data" : "Use demo feed"}
      </button>
      {snap.mode === "live" && !feed?.quotes_flowing ? (
        <button
          onClick={async () => {
            onError("");
            try {
              const started = await startSignIn();
              if (started.authorize_url) window.open(started.authorize_url, "_blank", "noopener");
            } catch (err) {
              onError(err instanceof Error ? err.message : "sign-in failed");
            }
          }}
        >
          Start Robinhood sign-in
        </button>
      ) : null}
    </p>
  );
}

function Performance({ snap }: { snap: Snapshot }) {
  const p = snap.performance;
  const cells = [
    ["Starting cash", p.starting_cash],
    ["Cash", p.cash],
    ["Reserved", p.reserved],
    ["Realized", p.realized_pnl],
    ["Unrealized", p.unrealized_pnl],
    ["Day", p.daily_pnl ?? "uncertain"],
    ["Round trips", String(p.trades)],
    ["Loss streak", String(p.consecutive_losses)],
  ];
  return (
    <>
      <p className="note">{p.disclaimer} These are simulated accounting figures, not a strategy result.</p>
      <div className="grid">
        {cells.map(([label, value]) => (
          <div className="card" key={label}>
            <span>{label}</span>
            <strong>{value}</strong>
          </div>
        ))}
      </div>
      <p className="note">
        Session {snap.session.date ?? "closed"} {snap.session.reason}. Flatten {snap.session.flatten_at ?? "n/a"}. Overnight positions are not allowed.
      </p>
    </>
  );
}

function Scanner({ snap }: { snap: Snapshot }) {
  return (
    <>
      <p className="note">Heuristic rank only. No win probability. Width is dynamic inside the $5 window.</p>
      <div className="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Spread</th>
            <th>Width</th>
            <th>Decision</th>
            <th>Limit</th>
            <th>Score</th>
          </tr>
        </thead>
        <tbody>
          {snap.scanner.length === 0 ? (
            <tr><td colSpan={5}>No candidates in the latest snapshot.</td></tr>
          ) : (
            snap.scanner.map((row) => (
              <tr key={String(row.spread_id)}>
                <td>{String(row.spread_id)}</td>
                <td>{String(row.width_dollars)}</td>
                <td>{row.accepted ? "accept" : String(row.reason)}</td>
                <td>{row.limit_ticks == null ? "" : String(row.limit_ticks)}</td>
                <td>{row.heuristic_score_uncalibrated == null ? "" : String(row.heuristic_score_uncalibrated)}</td>
              </tr>
            ))
          )}
        </tbody>
      </table>
      </div>
    </>
  );
}

function Orders({
  snap,
  onCancel,
  onClose,
}: {
  snap: Snapshot;
  onCancel: (id: string) => Promise<void>;
  onClose: () => Promise<void>;
}) {
  const working = snap.orders[0];
  return (
    <>
      <p className="note">{snap.banner}. Paper combo only. One position at a time.</p>
      {working ? (
        <p>
          Working {String(working.kind)} {String(working.side)} limit {String(working.limit_ticks)} · {String(working.rationale)} · {String(working.last_reason || working.status)}
          <button onClick={() => onCancel(String(working.id))}>Cancel</button>
        </p>
      ) : (
        <p>No working order.</p>
      )}
      {snap.position ? (
        <p>
          Open {String(snap.position.spread_id)} entry {String(snap.position.entry_debit_ticks)} initial exit {String(snap.position.initial_exit_ticks)}{" "}
          {snap.position.price_uncertain ? "price uncertain" : `bid ${String(snap.position.conservative_bid_ticks)}`}
          <button onClick={onClose}>Close (paper)</button>
        </p>
      ) : (
        <p>No open position.</p>
      )}
    </>
  );
}

function Journal({
  banner,
  rows,
  onLoad,
}: {
  banner: string;
  rows: Array<Record<string, unknown>>;
  onLoad: () => Promise<void>;
}) {
  return (
    <>
      <p className="note">{banner}</p>
      <button onClick={onLoad}>Refresh journal</button>
      <div className="table-wrap">
      <table>
        <tbody>
          {rows.length === 0 ? (
            <tr><td>Journal is empty until the engine records an event.</td></tr>
          ) : (
            rows.slice(-40).map((row, index) => (
              <tr key={`${String(row.ts)}-${index}`}>
                <td>{String(row.ts)}</td>
                <td>{String(row.code)}</td>
                <td>{String(row.message)}</td>
              </tr>
            ))
          )}
        </tbody>
      </table>
      </div>
    </>
  );
}

function Settings({
  snap,
  paused,
  entryStyle,
  stopText,
  onStyle,
  onStop,
  onSave,
  saved,
}: {
  snap: Snapshot;
  paused: boolean;
  entryStyle: string;
  stopText: string;
  onStyle: (value: string) => void;
  onStop: (value: string) => void;
  onSave: () => void;
  saved: string;
}) {
  const cfg = snap.config;
  return (
    <>
      <p className="note">{snap.banner}. Edits require the engine to be paused, disarmed, or stopped, and flat.</p>
      <div className="grid">
        <div className="card"><span>Symbol</span><strong>{String(cfg.symbol)}</strong></div>
        <div className="card"><span>Width</span><strong>{String(cfg.width_mode)}</strong></div>
        <div className="card"><span>Min gross</span><strong>$5</strong></div>
        <div className="card"><span>Hold</span><strong>60 min</strong></div>
        <div className="card"><span>Overnight</span><strong>never</strong></div>
        <div className="card"><span>Trade quota</span><strong>none</strong></div>
        <div className="card"><span>Order heartbeat</span><strong>1s</strong></div>
      </div>
      <p>
        <label>
          Entry{" "}
          <select value={entryStyle} onChange={(event) => onStyle(event.target.value)} disabled={!paused}>
            <option value="passive_bid">bid</option>
            <option value="bid_plus_one_tick">slightly above bid</option>
          </select>
        </label>
      </p>
      <p>
        <label>
          Stop experiment ticks (blank = off, not calibrated){" "}
          <input value={stopText} onChange={(event) => onStop(event.target.value)} disabled={!paused} />
        </label>
      </p>
      <button onClick={onSave} disabled={!paused}>Save</button>
      {saved ? <p className="ok">{saved}</p> : null}
    </>
  );
}

function Research({
  banner,
  data,
  onRun,
}: {
  banner: string;
  data: Record<string, unknown> | null;
  onRun: () => Promise<void>;
}) {
  return (
    <>
      <p className="note">{banner}. This fixture does not change the paper account and is not a profitability result.</p>
      <button onClick={onRun}>Run synthetic reference fixture</button>
      {data ? <pre>{JSON.stringify(data, null, 2)}</pre> : <p>No fixture has been run in this session.</p>}
    </>
  );
}

function Logs({ snap }: { snap: Snapshot }) {
  return (
    <>
      <p className="note">{snap.banner}</p>
      <div className="table-wrap">
      <table>
        <tbody>
          {snap.logs.length === 0 ? (
            <tr><td>No log lines yet.</td></tr>
          ) : (
            snap.logs.map((row, index) => (
              <tr key={`${row.ts}-${index}`}>
                <td>{row.ts}</td>
                <td>{row.message}</td>
              </tr>
            ))
          )}
        </tbody>
      </table>
      </div>
    </>
  );
}
