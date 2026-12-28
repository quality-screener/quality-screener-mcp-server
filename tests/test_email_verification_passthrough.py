
"""Unverified email/password owners get the backend's 403 message, not a generic 401."""

from __future__ import annotations

import httpx
import pytest
import asyncio
import importlib.util
import json
from pathlib import Path


_spec = importlib.util.spec_from_file_location("vercel_app", Path(__file__).resolve().parents[1] / "app.py")
assert _spec is not None and _spec.loader is not None
vercel_app = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vercel_app)
from qscreener_mcp import oauth

_REAL_ASYNC_CLIENT = httpx.AsyncClient
NEW = "Verify your email at https://qualityscreener.io/auth/verify-email, then retry"
OLD = "Email verification required"

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}


def _backend(monkeypatch: pytest.MonkeyPatch, status: int, body: object) -> None:
    
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/v1/cli/auth/whoami")
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(oauth.httpx, "AsyncClient", factory)


def _post(token: str | None = "cli-token") -> httpx.Response:
    """POST /mcp straight through the ASGI app, without starting its lifespan."""
    payload = json.dumps(INITIALIZE).encode()
    headers = [
        (b"host", b"localhost"),
        (b"accept", b"application/json, text/event-stream"),
        (b"content-type", b"application/json"),
        (b"content-length", str(len(payload)).encode()),
    ]
    if token:
        headers.append((b"authorization", ("Bearer " + token).encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 1234),
        "server": ("localhost", 443),
    }
    status = 0
    response_headers: list[tuple[bytes, bytes]] = []
    body = bytearray()
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status, response_headers
        if message["type"] == "http.response.start":
            status = message["status"]
            response_headers = list(message.get("headers", []))
        elif message["type"] == "http.response.body":
            body.extend(message.get("body", b""))

    asyncio.run(vercel_app.app(scope, receive, send))
    return httpx.Response(status, headers=response_headers, content=bytes(body))


@pytest.mark.parametrize("detail", [NEW, OLD])
def test_unverified_email_returns_403_with_backend_message(monkeypatch: pytest.MonkeyPatch, detail: str) -> None:
    _backend(monkeypatch, 403, {"detail": detail})
    response = _post()
    assert response.status_code == 403
    assert response.json()["error_description"] == detail
    assert detail in response.headers["www-authenticate"]


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (401, {"detail": "Invalid or expired CLI token."}),
        (403, {"detail": "Access restricted to authorized staging users"}),
        (403, "forbidden"),
        (500, {"detail": OLD}),
    ],
)
def test_other_failures_stay_401(monkeypatch: pytest.MonkeyPatch, status: int, body: object) -> None:
    _backend(monkeypatch, status, body)
    response = _post()
    assert response.status_code == 401
    assert "invalid_token" in response.headers.get("www-authenticate", "")


def test_missing_token_stays_401() -> None:
    response = _post(token=None)
    assert response.status_code == 401


def test_verified_token_is_not_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A valid token passes auth; handling the MCP session itself needs the lifespan."""
    _backend(monkeypatch, 200, {"user_id": "user-1"})
    try:
        response = _post()
    except RuntimeError as exc:
        # Auth passed and the request reached the session manager, which is not running here.
        assert "Task group is not initialized" in str(exc)
    else:
        assert response.status_code not in (401, 403)


def test_previous_refusal_does_not_leak_into_next_request(monkeypatch: pytest.MonkeyPatch) -> None:
    _backend(monkeypatch, 403, {"detail": NEW})
    assert _post().status_code == 403
    _backend(monkeypatch, 401, {"detail": "Invalid or expired CLI token."})
    assert _post().status_code == 401
    assert _post(token=None).status_code == 401
