export type Snapshot = {
  disclaimer: string;
  banner: string;
  mode: string;
  run_state: string;
  machine: string;
  halt_reason: string | null;
  resume_required: boolean;
  capture_valid: boolean;
  data_sufficient: boolean;
  feed_connected: boolean;
  entry_block: string | null;
  feed?: {
    source: string;
    quotes_flowing: boolean;
    auth_reason: string | null;
    disarm_reasons: string[];
    quote_age_ms: number | null;
    authorize_url: string | null;
    underlying: { bid_ticks: number; ask_ticks: number; age_ms: number | null; source_time: string | null } | null;
    profitability_claim: boolean;
  };
  clock_utc: string;
  clock_label: string;
  session: {
    date: string | null;
    closed: boolean;
    reason: string;
    entry_allowed: boolean;
    flatten_due: boolean;
    last_entry_at: string | null;
    flatten_at: string | null;
  };
  performance: {
    starting_cash: string;
    cash: string;
    reserved: string;
    realized_pnl: string;
    unrealized_pnl: string;
    daily_pnl: string | null;
    trades: number;
    consecutive_losses: number;
    positive_accounting_outcomes: number;
    negative_accounting_outcomes: number;
    validated_round_trips: number;
    profitability_claim: boolean;
    disclaimer: string;
  };
  scanner: Array<Record<string, unknown>>;
  orders: Array<Record<string, unknown>>;
  position: Record<string, unknown> | null;
  config: Record<string, unknown>;
  logs: Array<{ ts: string; level: string; message: string }>;
};

let token = "";

export async function bootstrap(): Promise<void> {
  const response = await fetch("/api/bootstrap");
  if (!response.ok) throw new Error("bootstrap failed");
  const body = (await response.json()) as { token: string };
  token = body.token;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    ...init,
    headers: {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
      ...(init?.headers ?? {}),
    },
  });
  if (!response.ok) {
    const text = await response.text();
    throw new Error(text || response.statusText);
  }
  return (await response.json()) as T;
}

export function loadSnapshot(): Promise<Snapshot> {
  return request<Snapshot>("/api/snapshot");
}

export function control(action: string): Promise<Snapshot> {
  return request<Snapshot>(`/api/control/${action}`, { method: "POST" });
}

export function setMode(mode: string): Promise<Snapshot> {
  return request<Snapshot>(`/api/mode/${mode}`, { method: "POST" });
}

export function startSignIn(): Promise<{ authorize_url: string | null; reason: string | null; status: string }> {
  return request("/api/live/authorize", { method: "POST" });
}

export function saveConfig(config: Record<string, unknown>): Promise<Snapshot> {
  return request<Snapshot>("/api/config", { method: "PUT", body: JSON.stringify(config) });
}

export function cancelOrder(id: string): Promise<Snapshot> {
  return request<Snapshot>(`/api/orders/${id}/cancel`, { method: "POST" });
}

export function closePosition(): Promise<Snapshot> {
  return request<Snapshot>("/api/position/close", { method: "POST" });
}

export function loadJournal(): Promise<{ rows: Array<Record<string, unknown>>; banner: string; disclaimer: string }> {
  return request("/api/journal");
}

export function runReference(): Promise<Record<string, unknown>> {
  return request("/api/research/reference", { method: "POST" });
}

export function connectSocket(onSnapshot: (snap: Snapshot) => void): WebSocket {
  const protocol = window.location.protocol === "https:" ? "wss" : "ws";
  const socket = new WebSocket(`${protocol}://${window.location.host}/ws?token=${encodeURIComponent(token)}`);
  socket.onmessage = (event) => {
    const body = JSON.parse(event.data) as { type: string } & Snapshot;
    if (body.type === "snapshot") onSnapshot(body);
  };
  return socket;
}
