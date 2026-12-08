"""The adapter cannot reach an order route, and the API stays on paper controls."""

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from app.clocks import ManualClock
from app.config import default_config
from app.engine import Engine
from app.main import create_app
from app.research import ANCHOR
from app.robinhood import (
    READ_ONLY_TOOLS,
    AllowlistRejected,
    LivePoller,
    McpError,
    RobinhoodReadOnlyClient,
    assess_capability,
    bind_arguments,
    instrument_lookup_args,
    parse_instruments,
    read_only_schemas,
)
from app.robinhood_auth import authorization_url, code_challenge
from app.storage import Storage

MUTATIONS = [
    "place_option_order",
    "review_option_order",
    "cancel_option_order",
    "exercise_option",
    "cancel_option_exercise",
    "place_equity_order",
    "review_equity_order",
    "cancel_equity_order",
    "place_crypto_order",
    "transfer",
]


def test_mutations_never_reach_the_network():
    def boom(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"network call {request.url}")

    client = RobinhoodReadOnlyClient(token="not-a-real-token", transport=httpx.MockTransport(boom))

    async def _reject(name: str) -> None:
        with pytest.raises(AllowlistRejected) as caught:
            await client.call(name, {"legs": []})
        assert caught.value.tool == name

    for name in MUTATIONS:
        asyncio.run(_reject(name))
    asyncio.run(client.aclose())


def test_schema_discovery_drops_order_tools_and_the_sign_in_url_hides_the_verifier():
    schemas = read_only_schemas(
        [
            {"name": "get_equity_quotes", "inputSchema": {"type": "object", "properties": {"symbols": {}}, "required": ["symbols"]}},
            {"name": "place_option_order", "inputSchema": {"type": "object", "properties": {"legs": {}}}},
            {"name": "review_option_order", "inputSchema": {"type": "object"}},
            {"name": "cancel_option_order", "inputSchema": {"type": "object"}},
            {"name": "exercise_option", "inputSchema": {"type": "object"}},
        ]
    )
    assert set(schemas) == {"get_equity_quotes"}
    assert bind_arguments(schemas["get_equity_quotes"], {"symbols": ["SPY"]}) == {"symbols": ["SPY"]}
    with pytest.raises(McpError):
        bind_arguments(schemas["get_equity_quotes"], {"symbols": ["SPY"], "side": "buy"})
    verifier = "local-verifier-not-for-the-browser"
    url = authorization_url(
        endpoint="https://robinhood.com/oauth",
        client_id="client",
        redirect_uri="http://127.0.0.1:9/callback",
        state="state",
        challenge=code_challenge(verifier),
        resource="https://agent.robinhood.com/mcp/trading",
    )
    assert "code_challenge_method=S256" in url
    assert verifier not in url
    assert "place_" not in url


def test_instrument_lookup_filters_tradability_on_the_response():
    args = instrument_lookup_args(chain_id="chain", expiration="2026-12-08", strike="720.0000", right="call")
    assert "tradability" not in args
    assert args["state"] == "active"
    assert args["expiration_dates"] == "2026-12-08"
    kept = parse_instruments(
        {
            "instruments": [
                {
                    "id": "keep",
                    "state": "active",
                    "tradability": "tradable",
                    "trade_value_multiplier": "100.0000",
                    "type": "call",
                    "expiration_date": "2026-12-08",
                    "strike_price": "720.0000",
                },
                {
                    "id": "drop",
                    "state": "active",
                    "tradability": "untradable",
                    "trade_value_multiplier": "100.0000",
                    "type": "put",
                    "expiration_date": "2026-12-08",
                    "strike_price": "721.0000",
                },
            ]
        }
    )
    assert [row["id"] for row in kept] == ["keep"]


def test_poller_tools_are_the_read_allowlist():
    assert set(LivePoller.TOOLS) <= READ_ONLY_TOOLS
    for name in LivePoller.TOOLS:
        assert not name.startswith(("place_", "review_", "cancel_", "exercise_"))
    public = [name for name in dir(RobinhoodReadOnlyClient) if not name.startswith("_")]
    for name in public:
        assert not name.startswith(("place", "review", "cancel", "exercise"))


def test_capability_fails_closed_without_a_session_or_fresh_quotes():
    now = ANCHOR
    equity = {
        "symbol": "SPY",
        "bid_ticks": 50_000,
        "ask_ticks": 50_010,
        "source_time": now,
        "receipt_time": now,
        "bid_size": 10,
        "ask_size": 10,
    }
    chain = {"id": "chain", "multiplier": 100, "expiration_dates": ["2026-12-08"]}
    quote = {
        "instrument_id": "opt",
        "bid_ticks": 120,
        "ask_ticks": 130,
        "bid_size": 10,
        "ask_size": 10,
        "source_time": now,
        "receipt_time": now,
    }
    closed = assess_capability(
        equity=equity,
        chain=chain,
        instruments=[{"id": "opt"}],
        option_quotes=[quote],
        now=now,
        session_open=False,
    )
    assert closed["data_sufficient"] is False
    assert "SESSION_CLOSED" in closed["reasons"]
    fresh = assess_capability(
        equity=equity,
        chain=chain,
        instruments=[{"id": "opt"}],
        option_quotes=[quote],
        now=now,
        session_open=True,
    )
    assert fresh["data_sufficient"] is True
    assert fresh["profitability_claim"] is False


def test_api_is_local_paper_and_config_edit_needs_a_pause():
    engine = Engine(
        config=default_config(),
        clock=ManualClock(ANCHOR),
        storage=Storage(":memory:"),
        mode="demo",
    )
    app = create_app(engine=engine, background=False, token="test-token")
    client = TestClient(app)
    assert client.get("/api/snapshot").status_code == 401
    boot = client.get("/api/bootstrap")
    assert boot.status_code == 200
    token = boot.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    status = client.get("/api/status", headers=headers)
    assert status.status_code == 200
    body = status.json()
    assert "DEMO" in body["banner"]
    assert "SIMULATED PAPER" in body["banner"]
    assert body["disclaimer"]
    paths = " ".join(getattr(route, "path", "") for route in app.routes)
    for banned in ("place", "review", "broker", "exercise"):
        assert banned not in paths
    denied = client.post("/api/control/start", headers=headers)
    assert denied.status_code == 409
    assert client.post("/api/control/arm", headers=headers).status_code == 200
    assert client.post("/api/control/start", headers=headers).status_code == 200
    locked = client.put("/api/config", headers=headers, json=default_config().model_dump())
    assert locked.status_code == 409
    assert locked.json()["detail"] == "PAUSE_REQUIRED"
    perf = client.get("/api/performance", headers=headers).json()
    assert perf["profitability_claim"] is False
    assert perf["starting_cash"] == "1000.00"
    reference = client.post("/api/research/reference", headers=headers).json()
    assert reference["profitability_claim"] is False
    assert reference["stop_is_calibrated"] is False
    assert reference["narrow_book"]["scanner_reason"] == "TARGET_LEQ_FEES_PLUS_MIN_GROSS"
