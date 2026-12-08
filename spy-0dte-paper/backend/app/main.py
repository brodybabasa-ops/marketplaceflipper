"""Local FastAPI process. Paper controls only. No brokerage order route."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.clocks import DemoClock, WallClock
from app.config import StrategyConfig, default_config
from app.demo_feed import DemoFeed, anchor_utc
from app.engine import Engine, EngineError
from app.research import ReplayRejected, play_events, run_reference_bundle
from app.research import _engine as throwaway_engine
from app.robinhood import CredentialsMissing, LivePoller, McpError, RateLimited, RobinhoodReadOnlyClient
from app.robinhood_auth import LocalClientAuth
from app.storage import Storage

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"


def load_env_file() -> None:
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, value = text.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _origins() -> list[str]:
    raw = os.environ.get(
        "SPY_PAPER_ORIGINS",
        "http://127.0.0.1:5173,http://localhost:5173,http://127.0.0.1:8000,http://localhost:8000",
    )
    return [part.strip() for part in raw.split(",") if part.strip()]


def _read_token() -> str | None:
    path = DATA / "session.token"
    try:
        text = path.read_text().strip()
    except OSError:
        return None
    return text or None


def _write_token(token: str) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    path = DATA / "session.token"
    path.write_text(token)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def create_app(*, engine: Engine | None = None, background: bool = False, token: str | None = None) -> FastAPI:
    load_env_file()
    # Reuse the localhost session so a process restart does not 401 the open desktop.
    session = token or _read_token() or secrets.token_urlsafe(32)
    if engine is None:
        db = os.environ.get("SPY_PAPER_DB", str(DATA / "paper.db"))
        if not os.path.isabs(db):
            db = str(ROOT / db)
        preferred = os.environ.get("SPY_PAPER_MODE", "live")
        mode = "demo" if preferred == "demo" else "live"
        storage = Storage(db)
        engine = Engine(
            config=default_config(),
            clock=DemoClock(anchor_utc()) if mode == "demo" else WallClock(),
            storage=storage,
            mode=mode,
        )
        saved = storage.load_engine_state()
        if mode == "demo" or (saved and saved.get("mode") == "live"):
            engine.restore()
        if mode == "live":
            engine.mode = "live"
            engine.data_sufficient = False
            engine.feed_connected = False
            engine.quotes_flowing = False
            engine.auth_reason = "AUTH_REQUIRED"
        background = True
        _write_token(session)
    app = FastAPI(title="SPY 0DTE paper", docs_url=None, redoc_url=None)
    app.state.engine = engine
    app.state.token = session
    app.state.background = background
    app.state.sockets = set()
    app.state.rh = RobinhoodReadOnlyClient()
    app.state.auth = LocalClientAuth(DATA / "robinhood-oauth.json")
    app.state.tasks = []
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_origins(),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT"],
        allow_headers=["Authorization", "Content-Type"],
    )

    @app.middleware("http")
    async def origin_gate(request: Request, call_next):
        origin = request.headers.get("origin")
        if origin is not None and origin not in _origins():
            return JSONResponse({"error": "ORIGIN"}, status_code=403)
        return await call_next(request)

    def authorized(request: Request) -> None:
        expected = request.app.state.token
        header = request.headers.get("authorization", "")
        supplied = header[7:] if header.lower().startswith("bearer ") else ""
        cookie = request.cookies.get("spy_session", "")
        if supplied != expected and cookie != expected:
            raise HTTPException(status_code=401, detail="AUTH")

    def snapshot():
        return app.state.engine.snapshot_view()

    def act(fn):
        try:
            fn()
        except EngineError as exc:
            raise HTTPException(status_code=409, detail=exc.code) from exc
        return snapshot()

    @app.get("/api/health")
    def health():
        eng = app.state.engine
        return {"ok": True, "mode": eng.mode, "banner": eng._banner(), "machine": eng.machine}

    @app.get("/api/bootstrap")
    def bootstrap(request: Request):
        host = request.client.host if request.client else ""
        if host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
            raise HTTPException(status_code=403, detail="LOCALHOST")
        response = JSONResponse({"token": app.state.token, "banner": app.state.engine._banner()})
        response.set_cookie("spy_session", app.state.token, httponly=True, samesite="strict")
        return response

    @app.get("/api/snapshot")
    def get_snapshot(request: Request):
        authorized(request)
        return snapshot()

    @app.get("/api/status")
    def status(request: Request):
        authorized(request)
        view = snapshot()
        return {key: view[key] for key in ("banner", "mode", "run_state", "machine", "halt_reason", "resume_required", "entry_block", "session", "disclaimer", "data_sufficient", "feed_connected", "capture_valid", "clock_utc", "clock_label")}

    @app.get("/api/performance")
    def performance(request: Request):
        authorized(request)
        return app.state.engine.performance_view()

    @app.get("/api/scanner")
    def scanner(request: Request):
        authorized(request)
        view = snapshot()
        return {"banner": view["banner"], "entry_block": view["entry_block"], "rows": view["scanner"], "shadow": view["shadow"], "disclaimer": view["disclaimer"]}

    @app.get("/api/orders")
    def orders(request: Request):
        authorized(request)
        view = snapshot()
        return {"working": view["orders"], "recent": view["recent_orders"], "banner": view["banner"]}

    @app.get("/api/position")
    def position(request: Request):
        authorized(request)
        view = snapshot()
        return {"position": view["position"], "banner": view["banner"]}

    @app.get("/api/journal")
    def journal(request: Request):
        authorized(request)
        rows = list(app.state.engine.journal)
        return {"rows": rows[-200:], "banner": app.state.engine._banner(), "disclaimer": snapshot()["disclaimer"]}

    @app.get("/api/logs")
    def logs(request: Request):
        authorized(request)
        return {"rows": list(app.state.engine.logs)[-200:], "banner": app.state.engine._banner()}

    @app.get("/api/config")
    def get_config(request: Request):
        authorized(request)
        return {"config": app.state.engine.config.model_dump(), "banner": app.state.engine._banner()}

    @app.put("/api/config")
    def put_config(request: Request, body: dict = Body(...)):
        authorized(request)
        try:
            parsed = StrategyConfig.model_validate(body)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors()) from exc
        return act(lambda: app.state.engine.update_config(parsed))

    @app.post("/api/control/{action}")
    def control(action: str, request: Request):
        authorized(request)
        eng = app.state.engine
        actions = {
            "arm": eng.arm,
            "start": eng.start,
            "pause": eng.pause,
            "resume": eng.resume,
            "stop": eng.stop,
            "emergency-flatten": eng.emergency_flatten,
        }
        if action not in actions:
            raise HTTPException(status_code=404, detail="UNKNOWN")
        return act(actions[action])

    @app.post("/api/orders/{order_id}/cancel")
    def cancel(order_id: str, request: Request):
        authorized(request)
        return act(lambda: app.state.engine.cancel_order(order_id))

    @app.post("/api/position/close")
    def close_position(request: Request):
        authorized(request)
        return act(app.state.engine.close_position)

    @app.post("/api/mode/{mode}")
    def set_mode(mode: str, request: Request):
        authorized(request)
        return act(lambda: app.state.engine.set_mode(mode))

    @app.post("/api/live/authorize")
    async def authorize(request: Request):
        authorized(request)
        url = await app.state.auth.begin()
        engine = app.state.engine
        engine.note_feed(
            connected=False,
            flowing=False,
            reason=app.state.auth.reason or "AUTH_REQUIRED",
            authorize_url=url,
        )
        return {
            "status": app.state.auth.status,
            "reason": app.state.auth.reason,
            "authorize_url": url,
            "banner": engine._banner(),
            "profitability_claim": False,
        }

    @app.post("/api/live/benchmark")
    async def benchmark(request: Request):
        authorized(request)
        eng = app.state.engine
        from app.calendar_nyse import session_for

        session = session_for(eng.clock.now_utc(), eng.config)
        report = await app.state.rh.benchmark(eng.clock.now_utc(), session_open=session.in_regular_hours(eng.clock.now_utc()))
        eng.apply_capability(report)
        report["banner"] = eng._banner()
        return report

    @app.get("/api/research")
    def research(request: Request):
        authorized(request)
        return {
            "banner": app.state.engine._banner(),
            "disclaimer": snapshot()["disclaimer"],
            "profitability_claim": False,
            "note": "Reference fixtures are synthetic accounting checks. They do not change this paper account.",
        }

    @app.post("/api/research/reference")
    def reference(request: Request):
        authorized(request)
        # Throwaway engines. The paper account on this process is not updated.
        return run_reference_bundle()

    @app.post("/api/research/replay")
    def replay(request: Request, body: dict = Body(...)):
        authorized(request)
        events = body.get("events")
        if not isinstance(events, list):
            raise HTTPException(status_code=400, detail="EVENTS")
        engine, _clock = throwaway_engine()
        try:
            return play_events(engine, events)
        except ReplayRejected as exc:
            raise HTTPException(status_code=400, detail=exc.code) from exc

    @app.websocket("/ws")
    async def ws(socket: WebSocket):
        token_q = socket.query_params.get("token", "")
        origin = socket.headers.get("origin")
        if origin is not None and origin not in _origins():
            await socket.close(code=4403)
            return
        if token_q != app.state.token:
            await socket.close(code=4401)
            return
        await socket.accept()
        app.state.sockets.add(socket)
        try:
            await socket.send_text(json.dumps({"type": "snapshot", **snapshot()}))
            while True:
                await socket.receive_text()
        except WebSocketDisconnect:
            app.state.sockets.discard(socket)
        except Exception:
            app.state.sockets.discard(socket)

    @app.on_event("startup")
    async def startup():
        if not app.state.background:
            return
        app.state.tasks = [
            asyncio.create_task(_feed_loop(app)),
            asyncio.create_task(_timer_loop(app)),
            asyncio.create_task(_broadcast_loop(app)),
        ]

    @app.on_event("shutdown")
    async def shutdown():
        for task in app.state.tasks:
            task.cancel()
        await app.state.rh.aclose()

    return app


async def _feed_loop(app: FastAPI) -> None:
    demo = DemoFeed()
    poller = LivePoller(app.state.rh, app.state.engine)
    while True:
        engine = app.state.engine
        if engine.mode == "demo" and engine.machine != "FAULT":
            engine.ingest(demo.build(engine.clock.now_utc()))
            await asyncio.sleep(0.25)
            continue
        if engine.mode == "live" and engine.machine != "FAULT":
            await _live_once(app, poller)
            await asyncio.sleep(poller.interval)
            continue
        await asyncio.sleep(0.5)


async def _live_once(app: FastAPI, poller: LivePoller) -> None:
    engine = app.state.engine
    auth = app.state.auth
    client = app.state.rh
    token = await auth.current_token()
    if not token:
        if auth.status == "idle":
            try:
                await auth.begin()
            except Exception:
                auth.status = "error"
                auth.reason = "AUTH_REQUIRED"
        client.token = None
        engine.note_feed(
            connected=False,
            flowing=False,
            reason=auth.reason or "AUTH_REQUIRED",
            authorize_url=auth.authorize_url,
        )
        poller.interval = 2.0
        return
    client.token = token
    was_flowing = engine.quotes_flowing
    try:
        await poller.poll_once()
        poller.interval = 1.0
    except CredentialsMissing:
        client.token = None
        client.schemas = {}
        client._ready = False
        engine.note_feed(connected=False, flowing=False, reason="AUTH_REQUIRED", authorize_url=auth.authorize_url)
    except RateLimited:
        poller.interval = min(max(poller.interval * 2, 2.0), 30.0)
        engine.note_feed(connected=engine.feed_connected, flowing=False, reason="RATE_LIMITED", age_ms=engine.quote_age_ms)
    except McpError as exc:
        poller.interval = min(max(poller.interval * 2, 2.0), 30.0)
        text = str(exc)
        if text.startswith("schema"):
            reason = "SCHEMA_INCOMPLETE"
        elif text.startswith("http_"):
            reason = "FEED_" + text.upper()
        else:
            reason = "FEED_ERROR"
        engine.note_feed(connected=False, flowing=False, reason=reason)
        if was_flowing:
            engine.on_feed_disconnect()
    except Exception:
        poller.interval = min(max(poller.interval * 2, 2.0), 30.0)
        engine.note_feed(connected=False, flowing=False, reason="FEED_ERROR")
        if was_flowing:
            engine.on_feed_disconnect()


async def _timer_loop(app: FastAPI) -> None:
    while True:
        app.state.engine.tick()
        await asyncio.sleep(app.state.engine.config.order_timer_ms / 1000)


async def _broadcast_loop(app: FastAPI) -> None:
    while True:
        if app.state.sockets:
            payload = json.dumps({"type": "snapshot", **app.state.engine.snapshot_view()})
            dead = []
            for socket in list(app.state.sockets):
                try:
                    await socket.send_text(payload)
                except Exception:
                    dead.append(socket)
            for socket in dead:
                app.state.sockets.discard(socket)
        await asyncio.sleep(app.state.engine.config.dashboard_interval_ms / 1000)


load_env_file()
app = create_app()
