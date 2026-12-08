"""Localhost OAuth for the Robinhood Trading MCP.

This is the authorization-code + PKCE flow published by the MCP server.
The callback listens on 127.0.0.1 only. Tokens stay in a mode-0600 file and
are never written to logs, the journal, or the dashboard.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import time
import urllib.parse
from pathlib import Path
from typing import Any

import httpx

DEFAULT_MCP_URL = "https://agent.robinhood.com/mcp/trading"
_OAUTH_ERRORS = frozenset(
    {
        "access_denied",
        "invalid_request",
        "invalid_scope",
        "server_error",
        "temporarily_unavailable",
        "unauthorized_client",
    }
)


def metadata_url(mcp_url: str) -> str:
    parsed = urllib.parse.urlparse(mcp_url)
    return f"{parsed.scheme}://{parsed.netloc}/.well-known/oauth-authorization-server{parsed.path}"


def code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def authorization_url(
    *,
    endpoint: str,
    client_id: str,
    redirect_uri: str,
    state: str,
    challenge: str,
    resource: str,
    scope: str = "internal",
) -> str:
    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": scope,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": resource,
        }
    )
    return f"{endpoint}?{query}"


class LocalClientAuth:
    """One in-process sign-in. A second begin() reuses the pending URL."""

    def __init__(self, store: Path, mcp_url: str | None = None):
        self.store = store
        self.mcp_url = mcp_url or os.environ.get("ROBINHOOD_MCP_URL", DEFAULT_MCP_URL)
        self.status = "idle"
        self.reason: str | None = "AUTH_REQUIRED"
        self.authorize_url: str | None = None
        self._lock = asyncio.Lock()
        self._waiting = False
        self._metadata: dict[str, Any] | None = None

    def using_env_token(self) -> bool:
        return bool(os.environ.get("ROBINHOOD_MCP_TOKEN", "").strip())

    async def current_token(self) -> str | None:
        env = os.environ.get("ROBINHOOD_MCP_TOKEN", "").strip()
        if env:
            self.status = "connected"
            self.reason = None
            self.authorize_url = None
            return env
        data = self._load()
        access = str(data.get("access_token") or "")
        expires = float(data.get("expires_at") or 0)
        if access and time.time() < expires - 30:
            self.status = "connected"
            self.reason = None
            return access
        if data.get("refresh_token") and data.get("client_id"):
            try:
                return await self._refresh(data)
            except Exception:
                self.status = "error"
                self.reason = "AUTH_REFRESH_FAILED"
                return None
        if self.status != "waiting":
            self.status = "idle"
            self.reason = "AUTH_REQUIRED"
        return None

    async def begin(self) -> str | None:
        """Start the loopback sign-in. Returns the URL the user must open."""
        if self.using_env_token():
            self.status = "connected"
            self.reason = None
            return None
        async with self._lock:
            if self._waiting and self.authorize_url:
                return self.authorize_url
            meta = await self._metadata_doc()
            verifier = secrets.token_urlsafe(64)
            state = secrets.token_urlsafe(24)
            challenge = code_challenge(verifier)
            future: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()

            async def on_connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                code: str | None = None
                try:
                    raw = await asyncio.wait_for(reader.read(8192), timeout=5)
                    code = self._code_from_request(raw, state)
                except Exception:
                    self.reason = "AUTH_CALLBACK_FAILED"
                finally:
                    body = (
                        "<!doctype html><title>SPY paper</title>"
                        "<p>Return to the paper app at http://127.0.0.1:5173. "
                        "No order was sent.</p>"
                    ).encode()
                    head = (
                        "HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
                    ).encode()
                    try:
                        writer.write(head + body)
                        await writer.drain()
                    except Exception:
                        pass
                    writer.close()
                    if not future.done():
                        future.set_result(code)

            server = await asyncio.start_server(on_connect, "127.0.0.1", 0)
            sockets = server.sockets or []
            if not sockets:
                self.status = "error"
                self.reason = "AUTH_LISTENER_FAILED"
                return None
            port = sockets[0].getsockname()[1]
            redirect = f"http://127.0.0.1:{port}/callback"
            client_id = await self._register(meta["registration_endpoint"], redirect)
            url = authorization_url(
                endpoint=meta["authorization_endpoint"],
                client_id=client_id,
                redirect_uri=redirect,
                state=state,
                challenge=challenge,
                resource=self.mcp_url,
                scope=(meta.get("scopes_supported") or ["internal"])[0],
            )
            self.authorize_url = url
            self.status = "waiting"
            self.reason = "AUTH_WAITING"
            self._waiting = True
            asyncio.create_task(
                self._finish(
                    server=server,
                    future=future,
                    verifier=verifier,
                    client_id=client_id,
                    redirect=redirect,
                    meta=meta,
                )
            )
            return url

    async def _finish(
        self,
        *,
        server: asyncio.Server,
        future: asyncio.Future[str | None],
        verifier: str,
        client_id: str,
        redirect: str,
        meta: dict[str, Any],
    ) -> None:
        code: str | None = None
        try:
            code = await asyncio.wait_for(future, timeout=600)
        except asyncio.TimeoutError:
            self.reason = "AUTH_TIMEOUT"
            self.status = "error"
        finally:
            server.close()
            await server.wait_closed()
            self._waiting = False
        if not code:
            self.authorize_url = None
            if self.reason == "AUTH_WAITING":
                self.reason = "AUTH_DENIED"
                self.status = "error"
            return
        try:
            await self._exchange(
                token_endpoint=meta["token_endpoint"],
                code=code,
                verifier=verifier,
                client_id=client_id,
                redirect=redirect,
            )
        except Exception:
            self.status = "error"
            self.reason = "AUTH_EXCHANGE_FAILED"
            self.authorize_url = None
            return
        self.status = "connected"
        self.reason = None
        self.authorize_url = None

    def _code_from_request(self, raw: bytes, state: str) -> str | None:
        line = raw.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
        parts = line.split(" ")
        if len(parts) < 2 or not parts[1].startswith("/callback"):
            self.reason = "AUTH_CALLBACK_FAILED"
            return None
        query = urllib.parse.parse_qs(urllib.parse.urlparse(parts[1]).query)
        if query.get("state", [None])[0] != state:
            self.reason = "AUTH_STATE_MISMATCH"
            return None
        error = query.get("error", [None])[0]
        if error:
            self.reason = "OAUTH_" + (error if error in _OAUTH_ERRORS else "access_denied").upper()
            return None
        code = query.get("code", [None])[0]
        if not code:
            self.reason = "AUTH_CALLBACK_FAILED"
            return None
        return code

    async def _metadata_doc(self) -> dict[str, Any]:
        if self._metadata is not None:
            return self._metadata
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(metadata_url(self.mcp_url))
        if response.status_code >= 400:
            raise RuntimeError("metadata")
        body = response.json()
        for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
            if key not in body:
                raise RuntimeError("metadata")
        self._metadata = body
        return body

    async def _register(self, endpoint: str, redirect: str) -> str:
        payload = {
            "client_name": "spy-0dte-paper",
            "redirect_uris": [redirect],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": "internal",
        }
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(endpoint, json=payload)
        if response.status_code >= 400:
            raise RuntimeError("register")
        client_id = response.json().get("client_id")
        if not client_id:
            raise RuntimeError("register")
        return str(client_id)

    async def _exchange(
        self,
        *,
        token_endpoint: str,
        code: str,
        verifier: str,
        client_id: str,
        redirect: str,
    ) -> None:
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": self.mcp_url,
        }
        await self._save_token_response(token_endpoint, form, client_id)

    async def _refresh(self, data: dict[str, Any]) -> str:
        meta = await self._metadata_doc()
        form = {
            "grant_type": "refresh_token",
            "refresh_token": data["refresh_token"],
            "client_id": data["client_id"],
            "resource": self.mcp_url,
        }
        await self._save_token_response(meta["token_endpoint"], form, str(data["client_id"]))
        saved = self._load()
        token = str(saved.get("access_token") or "")
        if not token:
            raise RuntimeError("refresh")
        self.status = "connected"
        self.reason = None
        return token

    async def _save_token_response(self, endpoint: str, form: dict[str, str], client_id: str) -> None:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(endpoint, data=form, headers={"Accept": "application/json"})
        if response.status_code >= 400 and "resource" in form:
            reduced = {key: value for key, value in form.items() if key != "resource"}
            async with httpx.AsyncClient(timeout=20) as client:
                response = await client.post(endpoint, data=reduced, headers={"Accept": "application/json"})
        if response.status_code >= 400:
            raise RuntimeError("token")
        body = response.json()
        access = body.get("access_token")
        if not access:
            raise RuntimeError("token")
        previous = self._load()
        expires_in = int(body.get("expires_in") or 300)
        saved = {
            "client_id": client_id,
            "access_token": access,
            "refresh_token": body.get("refresh_token") or previous.get("refresh_token"),
            "expires_at": time.time() + expires_in,
            "scope": body.get("scope") or "internal",
        }
        self._save(saved)

    def _load(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.store.read_text())
        except Exception:
            return {}
        return raw if isinstance(raw, dict) else {}

    def _save(self, data: dict[str, Any]) -> None:
        self.store.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.store.with_suffix(".tmp")
        temporary.write_text(json.dumps(data))
        os.chmod(temporary, 0o600)
        temporary.replace(self.store)
        os.chmod(self.store, 0o600)
