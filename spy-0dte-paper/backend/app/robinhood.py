"""Read-only Robinhood Trading MCP adapter.

The process may call only the allowlisted market-data tools. Order, review,
cancel, exercise, and transfer tools are rejected before any network I/O.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from typing import Any

import httpx

from app.market_data import age_ms
from app.money import parse_equity_cents, parse_exact_cent_ticks

READ_ONLY_TOOLS = frozenset(
    {
        "get_equity_quotes",
        "get_option_chains",
        "get_option_instruments",
        "get_option_quotes",
        "get_equity_price_book",
        "get_equity_historicals",
    }
)

REQUIRED_BENCHMARK_TOOLS = (
    "get_equity_quotes",
    "get_option_chains",
    "get_option_instruments",
    "get_option_quotes",
)


def read_only_schemas(tools: list) -> dict[str, dict]:
    """Keep allowlisted tool schemas. Mutation tools are dropped here."""
    found: dict[str, dict] = {}
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        if name not in READ_ONLY_TOOLS:
            continue
        schema = tool.get("inputSchema") or {}
        found[str(name)] = schema if isinstance(schema, dict) else {}
    return found


def bind_arguments(schema: dict, values: dict) -> dict:
    """Send only the arguments the discovered schema names. Otherwise fail closed."""
    props = schema.get("properties") or {}
    if not isinstance(props, dict):
        raise McpError("schema_mismatch")
    if any(key not in props for key in values):
        raise McpError("schema_mismatch")
    required = schema.get("required") or []
    if any(name not in values for name in required):
        raise McpError("schema_mismatch")
    return dict(values)

MUTATION_PREFIXES = (
    "place_",
    "review_",
    "cancel_",
    "exercise_",
    "transfer",
    "update_",
    "delete_",
    "add_",
    "remove_",
    "create_",
    "follow_",
    "unfollow_",
    "mark_",
    "decline_",
    "set_",
)

DEFAULT_URL = "https://agent.robinhood.com/mcp/trading"


class AllowlistRejected(Exception):
    def __init__(self, tool: str):
        self.tool = tool
        self.mutation = tool.startswith(MUTATION_PREFIXES) or "exercise" in tool or "transfer" in tool
        kind = "mutation" if self.mutation else "not_allowlisted"
        super().__init__(f"{kind}:{tool}")


class CredentialsMissing(Exception):
    pass


class RateLimited(Exception):
    pass


class McpError(Exception):
    pass


def resolve_token() -> str | None:
    """Env first. On Windows, optional Credential Manager via keyring. Never log the value."""
    env = os.environ.get("ROBINHOOD_MCP_TOKEN", "").strip()
    if env:
        return env
    if sys.platform != "win32":
        return None
    try:
        import keyring  # type: ignore
    except Exception:
        return None
    service = os.environ.get("ROBINHOOD_MCP_CREDENTIAL_SERVICE", "spy-0dte-paper")
    username = os.environ.get("ROBINHOOD_MCP_CREDENTIAL_USERNAME", "ROBINHOOD_MCP_TOKEN")
    try:
        value = keyring.get_password(service, username)
    except Exception:
        return None
    if not value:
        return None
    return str(value).strip() or None


def unwrap(payload: Any) -> Any:
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        return payload["data"]
    return payload


def parse_equity_quote(payload: Any, receipt: datetime) -> dict:
    body = unwrap(payload)
    results = body.get("results") if isinstance(body, dict) else None
    if not results:
        raise McpError("equity quote missing")
    quote = results[0].get("quote") or {}
    if quote.get("symbol") != "SPY":
        raise McpError("not SPY")
    bid_time = _parse_time(quote.get("venue_bid_time"))
    ask_time = _parse_time(quote.get("venue_ask_time"))
    source = _older(bid_time, ask_time)
    return {
        "symbol": "SPY",
        "bid_ticks": parse_equity_cents(quote.get("bid_price")),
        "ask_ticks": parse_equity_cents(quote.get("ask_price")),
        "source_time": source,
        "receipt_time": receipt,
        "bid_size": quote.get("bid_size"),
        "ask_size": quote.get("ask_size"),
    }


def parse_chain(payload: Any) -> dict:
    body = unwrap(payload)
    chains = body.get("chains") if isinstance(body, dict) else None
    if not chains:
        raise McpError("chain missing")
    chosen = None
    for chain in chains:
        if chain.get("symbol") != "SPY":
            continue
        multiplier = str(chain.get("trade_value_multiplier", ""))
        if not multiplier.startswith("100"):
            continue
        if chain.get("settle_on_open") is True:
            continue
        chosen = chain
        break
    if chosen is None:
        raise McpError("no standard SPY chain")
    return {
        "id": chosen["id"],
        "expiration_dates": list(chosen.get("expiration_dates") or []),
        "multiplier": 100,
    }


def instrument_lookup_args(
    *,
    chain_id: str,
    expiration: str,
    strike: str | None = None,
    right: str | None = None,
) -> dict:
    """Arguments for get_option_instruments.

    The tradability query parameter returns an empty book even when the
    contract's own tradability field is tradable. Filter that field on the
    response instead.
    """
    args = {"chain_id": chain_id, "expiration_dates": expiration, "state": "active"}
    if strike is not None:
        args["strike_price"] = strike
    if right is not None:
        args["type"] = right
    return args


def parse_instruments(payload: Any) -> list[dict]:
    body = unwrap(payload)
    rows = []
    for item in body.get("instruments") or []:
        if item.get("state") != "active" or item.get("tradability") != "tradable":
            continue
        if str(item.get("trade_value_multiplier", "")).startswith("100") is False:
            continue
        if item.get("type") not in ("call", "put"):
            continue
        rows.append(
            {
                "id": item["id"],
                "expiration": item["expiration_date"],
                "strike_ticks": parse_exact_cent_ticks(item["strike_price"]),
                "right": item["type"],
                "multiplier": 100,
            }
        )
    return rows


def _safe_option_quotes(payload: Any, receipt: datetime) -> list[dict]:
    """Drop a malformed contract instead of inventing a price for it."""
    body = unwrap(payload)
    rows = []
    for item in body.get("results") or []:
        try:
            rows.extend(parse_option_quotes({"results": [item]}, receipt))
        except (McpError, ValueError, KeyError, TypeError):
            continue
    return rows


def parse_option_quotes(payload: Any, receipt: datetime) -> list[dict]:
    body = unwrap(payload)
    rows = []
    for item in body.get("results") or []:
        quote = item.get("quote") or item
        if not isinstance(quote, dict):
            continue
        rows.append(
            {
                "instrument_id": quote.get("instrument_id") or item.get("instrument_id"),
                "bid_ticks": parse_exact_cent_ticks(quote.get("bid_price")),
                "ask_ticks": parse_exact_cent_ticks(quote.get("ask_price")),
                "bid_size": quote.get("bid_size"),
                "ask_size": quote.get("ask_size"),
                "source_time": _parse_time(quote.get("updated_at")),
                "receipt_time": receipt,
            }
        )
    return rows


def assess_capability(
    *,
    equity: dict,
    chain: dict,
    instruments: list[dict],
    option_quotes: list[dict],
    now: datetime,
    session_open: bool,
    max_age_ms: int = 1000,
) -> dict:
    reasons: list[str] = []
    if not session_open:
        reasons.append("SESSION_CLOSED")
    if chain.get("multiplier") != 100:
        reasons.append("NONSTANDARD_DELIVERABLE")
    if not instruments:
        reasons.append("NO_CONTRACTS")
    source = equity.get("source_time")
    if source is None:
        reasons.append("MISSING_TIMESTAMP")
    else:
        age = age_ms(source, equity["receipt_time"], now)
        if age is None or age > max_age_ms:
            reasons.append("STALE_UNDERLYING")
    if equity.get("bid_ticks", 0) <= 0 or equity.get("ask_ticks", 0) <= 0:
        reasons.append("QUOTE_MALFORMED")
    if equity.get("bid_ticks", 0) > equity.get("ask_ticks", 0):
        reasons.append("QUOTE_CROSSED")
    if not option_quotes:
        reasons.append("NO_OPTION_QUOTES")
    for quote in option_quotes:
        if quote.get("source_time") is None:
            reasons.append("MISSING_TIMESTAMP")
            break
        if quote.get("bid_size") is None or quote.get("ask_size") is None:
            reasons.append("MISSING_SIZE")
            break
        age = age_ms(quote["source_time"], quote["receipt_time"], now)
        if age is None or age > max_age_ms:
            reasons.append("STALE_OPTION")
            break
        if quote["bid_ticks"] <= 0 or quote["ask_ticks"] <= 0 or quote["bid_ticks"] > quote["ask_ticks"]:
            reasons.append("QUOTE_MALFORMED")
            break
    # Unique, stable order.
    deduped = list(dict.fromkeys(reasons))
    return {
        "data_sufficient": not deduped,
        "reasons": deduped,
        "profitability_claim": False,
    }


def _parse_time(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _older(a: datetime | None, b: datetime | None) -> datetime | None:
    if a is None or b is None:
        return None
    return a if a <= b else b


def _tool_payload(result: Any) -> Any:
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        for part in result["content"]:
            if isinstance(part, dict) and part.get("type") == "text":
                try:
                    return json.loads(part["text"])
                except json.JSONDecodeError:
                    return {"text": part["text"]}
    return result


def _parse_http_body(response: httpx.Response) -> dict:
    text = response.text
    ctype = response.headers.get("content-type", "")
    if "text/event-stream" in ctype or text.lstrip().startswith("data:"):
        for line in text.splitlines():
            if line.startswith("data:"):
                parsed = json.loads(line[5:].strip())
                if isinstance(parsed, dict):
                    return parsed
        raise McpError("empty event stream")
    parsed = response.json()
    if not isinstance(parsed, dict):
        raise McpError("malformed rpc")
    return parsed


class RobinhoodReadOnlyClient:
    """Authenticated MCP client. `call` refuses anything outside the allowlist."""

    def __init__(
        self,
        *,
        url: str | None = None,
        token: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.url = url or os.environ.get("ROBINHOOD_MCP_URL", DEFAULT_URL)
        self.token = token if token is not None else resolve_token()
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._session_id: str | None = None
        self._ready = False
        self._rpc_id = 1
        self.schemas: dict[str, dict] = {}

    def ensure_allowed(self, tool: str) -> None:
        if tool not in READ_ONLY_TOOLS:
            raise AllowlistRejected(tool)

    async def discover_tools(self) -> dict[str, dict]:
        """tools/list at runtime. The allowlist is applied to the result."""
        if self.schemas and all(name in self.schemas for name in REQUIRED_BENCHMARK_TOOLS):
            return self.schemas
        if not self.token:
            raise CredentialsMissing()
        result = await self._rpc("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) else None
        found = read_only_schemas(tools or [])
        missing = [name for name in REQUIRED_BENCHMARK_TOOLS if name not in found]
        if missing:
            raise McpError("schema_incomplete")
        self.schemas = found
        return found

    async def call(self, tool: str, arguments: dict) -> Any:
        # Allowlist before credentials and before any socket.
        self.ensure_allowed(tool)
        if not self.token:
            raise CredentialsMissing()
        if tool not in self.schemas:
            raise McpError("schema_not_discovered")
        bound = bind_arguments(self.schemas[tool], arguments)
        return await self._rpc("tools/call", {"name": tool, "arguments": bound})

    async def _rpc(self, method: str, params: dict) -> Any:
        client = await self._http()
        await self._ensure_session(client)
        payload = {"jsonrpc": "2.0", "id": self._rpc_id, "method": method, "params": params}
        self._rpc_id += 1
        response = await client.post(self.url, json=payload, headers=self._headers())
        if response.status_code == 429:
            raise RateLimited()
        if response.status_code >= 400:
            raise McpError(f"http_{response.status_code}")
        body = _parse_http_body(response)
        if "error" in body:
            raise McpError("rpc_error")
        result = body.get("result")
        if method == "tools/call":
            return _tool_payload(result)
        return result if isinstance(result, dict) else {}

    async def benchmark(self, now: datetime, *, session_open: bool) -> dict:
        if not self.token:
            return {"data_sufficient": False, "reasons": ["NO_CREDENTIALS"], "profitability_claim": False, "called_tools": []}
        called: list[str] = []
        try:
            await self.discover_tools()
            called.append("tools/list")
            equity_raw = await self.call("get_equity_quotes", {"symbols": ["SPY"]})
            called.append("get_equity_quotes")
            equity = parse_equity_quote(equity_raw, now)
            chain_raw = await self.call("get_option_chains", {"underlying_symbol": "SPY"})
            called.append("get_option_chains")
            chain = parse_chain(chain_raw)
            inst_raw = await self.call(
                "get_option_instruments",
                instrument_lookup_args(
                    chain_id=chain["id"],
                    expiration=equity["receipt_time"].date().isoformat(),
                ),
            )
            called.append("get_option_instruments")
            instruments = parse_instruments(inst_raw)[:4]
            ids = [row["id"] for row in instruments]
            quotes: list[dict] = []
            if ids:
                q_raw = await self.call("get_option_quotes", {"instrument_ids": ids})
                called.append("get_option_quotes")
                quotes = parse_option_quotes(q_raw, now)
            optional_note = None
            try:
                await self.call("get_equity_price_book", {"symbols": ["SPY"]})
                called.append("get_equity_price_book")
            except (McpError, RateLimited, CredentialsMissing):
                optional_note = "PRICE_BOOK_UNAVAILABLE"
        except CredentialsMissing:
            return {"data_sufficient": False, "reasons": ["NO_CREDENTIALS"], "profitability_claim": False, "called_tools": called}
        except AllowlistRejected:
            raise
        except Exception:
            return {"data_sufficient": False, "reasons": ["BENCHMARK_FAILED"], "profitability_claim": False, "called_tools": called}
        report = assess_capability(
            equity=equity,
            chain=chain,
            instruments=instruments,
            option_quotes=quotes,
            now=now,
            session_open=session_open,
        )
        report["called_tools"] = called
        if optional_note:
            report["optional"] = optional_note
        return report

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(transport=self._transport, timeout=10.0)
        return self._client

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self.token}",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    async def _ensure_session(self, client: httpx.AsyncClient) -> None:
        if self._ready:
            return
        payload = {
            "jsonrpc": "2.0",
            "id": self._rpc_id,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "spy-0dte-paper", "version": "1.0.0"},
            },
        }
        self._rpc_id += 1
        response = await client.post(self.url, json=payload, headers=self._headers())
        if response.status_code == 429:
            raise RateLimited()
        if response.status_code >= 400:
            raise McpError(f"http_{response.status_code}")
        self._session_id = response.headers.get("mcp-session-id")
        _parse_http_body(response)
        notice = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        await client.post(self.url, json=notice, headers=self._headers())
        self._ready = True


class LivePoller:
    """Bounded SPY quote poller. It has no order methods."""

    TOOLS = REQUIRED_BENCHMARK_TOOLS

    def __init__(self, client: RobinhoodReadOnlyClient, engine) -> None:
        self.client = client
        self.engine = engine
        self.interval = 1.0
        self._generation = 0
        self._chain_id: str | None = None
        self._instruments: list[dict] = []
        self._instruments_at = 0.0
        self._instrument_expiration: str | None = None

    async def run(self) -> None:
        import asyncio

        while True:
            try:
                await self.poll_once()
                self.interval = 1.0
                sleep_for = 1.0
            except RateLimited:
                self.interval = min(self.interval * 2, 30.0)
                sleep_for = self.interval
            except CredentialsMissing:
                self.engine.data_sufficient = False
                self.engine.on_feed_disconnect()
                sleep_for = 5.0
            except Exception:
                self.engine.on_feed_disconnect()
                sleep_for = min(self.interval * 2, 30.0)
                self.interval = sleep_for
            await asyncio.sleep(sleep_for)

    async def poll_once(self) -> None:
        # Local import avoids a cycle at module import.
        from app.calendar_nyse import session_for
        from app.models import LegQuote, MarketSnapshot, UnderlyingQuote

        now = self.engine.clock.now_utc()
        session = session_for(now, self.engine.config)
        await self.client.discover_tools()
        equity_raw = await self.client.call("get_equity_quotes", {"symbols": ["SPY"]})
        equity = parse_equity_quote(equity_raw, now)
        age = None
        if equity.get("source_time") is not None:
            age = age_ms(equity["source_time"], equity["receipt_time"], now)
        self.engine.last_underlying = {
            "symbol": "SPY",
            "bid_ticks": equity["bid_ticks"],
            "ask_ticks": equity["ask_ticks"],
            "source_time": None if equity["source_time"] is None else equity["source_time"].isoformat(),
            "age_ms": age,
        }
        legs: list[LegQuote] = []
        quotes: list[dict] = []
        instruments: list[dict] = []
        if session.session_date is not None:
            instruments = await self._instruments_for(session.session_date.isoformat(), equity)
            by_id = {row["id"]: row for row in instruments}
            ids = list(by_id)
            for start in range(0, len(ids), 20):
                chunk = ids[start : start + 20]
                if not chunk:
                    continue
                raw = await self.client.call("get_option_quotes", {"instrument_ids": chunk})
                quotes.extend(_safe_option_quotes(raw, now))
            for quote in quotes:
                meta = by_id.get(quote["instrument_id"])
                if meta is None or quote["source_time"] is None:
                    continue
                legs.append(
                    LegQuote(
                        instrument_id=quote["instrument_id"],
                        strike_ticks=meta["strike_ticks"],
                        right=meta["right"],
                        bid_ticks=quote["bid_ticks"],
                        ask_ticks=quote["ask_ticks"],
                        bid_size=quote["bid_size"] if isinstance(quote["bid_size"], int) else None,
                        ask_size=quote["ask_size"] if isinstance(quote["ask_size"], int) else None,
                        source_time=quote["source_time"],
                        receipt_time=now,
                        expiration=session.session_date,
                        multiplier=100,
                    )
                )
        if equity["source_time"] is None:
            self.engine.note_feed(connected=False, flowing=False, reason="MISSING_TIMESTAMP", age_ms=age)
            return
        try:
            fresh_now = self.engine.clock.now_utc()
            fresh = parse_equity_quote(
                await self.client.call("get_equity_quotes", {"symbols": ["SPY"]}),
                fresh_now,
            )
            if fresh.get("source_time") is not None:
                equity = fresh
                now = fresh_now
                age = age_ms(equity["source_time"], equity["receipt_time"], now)
                self.engine.last_underlying = {
                    "symbol": "SPY",
                    "bid_ticks": equity["bid_ticks"],
                    "ask_ticks": equity["ask_ticks"],
                    "source_time": equity["source_time"].isoformat(),
                    "age_ms": age,
                }
        except (McpError, RateLimited, CredentialsMissing):
            pass
        self._generation += 1
        snap = MarketSnapshot(
            underlying=UnderlyingQuote(
                symbol="SPY",
                bid_ticks=equity["bid_ticks"],
                ask_ticks=equity["ask_ticks"],
                bid_size=equity["bid_size"] if isinstance(equity["bid_size"], int) else None,
                ask_size=equity["ask_size"] if isinstance(equity["ask_size"], int) else None,
                source_time=equity["source_time"],
                receipt_time=now,
            ),
            legs=tuple(legs),
            generation=self._generation,
            source="robinhood",
            label="LIVE",
            receipt_time=now,
        )
        self.engine.ingest(snap)
        report = assess_capability(
            equity=equity,
            chain={"multiplier": 100},
            instruments=instruments,
            option_quotes=quotes,
            now=now,
            session_open=session.in_regular_hours(now),
        )
        if not instruments:
            report["reasons"] = list(dict.fromkeys([*report["reasons"], "NO_ACTIVE_0DTE"]))
            report["data_sufficient"] = False
        self.engine.apply_capability(report)
        self.engine.note_feed(
            connected=True,
            flowing=True,
            reason=None,
            disarm=report["reasons"],
            age_ms=age,
        )

    async def _instruments_for(self, expiration: str, equity: dict) -> list[dict]:
        now_mono = self.engine.clock.now_mono()
        if (
            self._instruments
            and self._instrument_expiration == expiration
            and now_mono - self._instruments_at < 60
        ):
            return self._instruments
        chain = parse_chain(await self.client.call("get_option_chains", {"underlying_symbol": "SPY"}))
        self._chain_id = chain["id"]
        spot = (equity["bid_ticks"] + equity["ask_ticks"]) // 2
        center = int(round(spot / 100.0))
        found: list[dict] = []
        for strike in range(center - 5, center + 6):
            for right in ("call", "put"):
                raw = await self.client.call(
                    "get_option_instruments",
                    instrument_lookup_args(
                        chain_id=chain["id"],
                        expiration=expiration,
                        strike=f"{strike}.0000",
                        right=right,
                    ),
                )
                found.extend(parse_instruments(raw))
        self._instruments = found
        self._instruments_at = now_mono
        self._instrument_expiration = expiration
        return found
