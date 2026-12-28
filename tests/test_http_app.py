"""Tests for the ASGI / Vercel entrypoint and public-URL resolution."""

from pathlib import Path

import pytest
from starlette.routing import Mount, Route

from qscreener_mcp import server


def _route_paths(app: object) -> list[str]:
    """Collect path strings from a Starlette (or mounted FastAPI) app."""
    paths: list[str] = []
    routes = getattr(app, "routes", []) or []
    for route in routes:
        path = getattr(route, "path", None)
        if path:
            paths.append(path)
        if isinstance(route, Mount) and hasattr(route, "app"):
            paths.extend(_route_paths(route.app))
        elif isinstance(route, Route):
            continue
    return paths


def test_http_transport_is_stateless() -> None:
    """Serverless hosts cannot keep Streamable HTTP sessions in process memory."""
    assert server.mcp.settings.stateless_http is True
    assert server.mcp.settings.json_response is True


def test_http_app_exposes_mcp_oauth_and_callback_routes() -> None:
    """The ASGI app must serve /mcp, well-known metadata, and /oauth/callback."""
    app = server.http_app()
    paths = _route_paths(app)
    assert "/mcp" in paths
    assert "/oauth/callback" in paths
    assert any(p.endswith("/oauth-authorization-server") or "/.well-known/" in p for p in paths)
    assert "/authorize" in paths
    assert "/token" in paths
    assert "/register" in paths


def test_vercel_app_mounts_the_mcp_routes() -> None:
    """Vercel loads FastAPI ``app`` from app.py; the MCP routes sit underneath."""
    import app as vercel_app

    assert vercel_app.app is not None
    paths = _route_paths(vercel_app.app)
    assert "/mcp" in paths
    assert "/oauth/callback" in paths
    assert "/authorize" in paths


def test_public_url_prefers_explicit_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QSCREENER_MCP_PUBLIC_URL", "https://mcp.example.com/")
    monkeypatch.setenv("VERCEL_URL", "preview.vercel.app")
    assert server._public_url() == "https://mcp.example.com"


def test_public_url_falls_back_to_vercel_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QSCREENER_MCP_PUBLIC_URL", raising=False)
    monkeypatch.setenv("VERCEL_URL", "my-app-abc.vercel.app")
    assert server._public_url() == "https://my-app-abc.vercel.app"


def test_public_url_accepts_vercel_url_with_scheme(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QSCREENER_MCP_PUBLIC_URL", raising=False)
    monkeypatch.setenv("VERCEL_URL", "https://already-schemed.vercel.app")
    assert server._public_url() == "https://already-schemed.vercel.app"


def test_public_url_localhost_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QSCREENER_MCP_PUBLIC_URL", raising=False)
    monkeypatch.delenv("VERCEL_URL", raising=False)
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.delenv("QSCREENER_MCP_PORT", raising=False)
    assert server._public_url() == "http://localhost:8080"


def test_app_py_exists_at_repo_root() -> None:
    """Vercel’s Python preset looks for app.py next to pyproject.toml."""
    assert (Path(__file__).resolve().parents[1] / "app.py").is_file()


def test_mcp_http_methods_on_vercel_app() -> None:
    """GET/HEAD /mcp return 405; POST still reaches the MCP handler.

    A single TestClient context is required: StreamableHTTPSessionManager.run()
    can only start once on the module-level Vercel ``app``.
    """
    from fastapi.testclient import TestClient

    import app as vercel_app

    with TestClient(vercel_app.app) as client:
        for path in ("/mcp", "/mcp/"):
            response = client.get(path)
            assert response.status_code == 405, path
            assert "POST" in response.headers.get("allow", "")

        head = client.head("/mcp")
        assert head.status_code == 405
        assert "POST" in head.headers.get("allow", "")

        posted = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert posted.status_code != 405
        assert posted.status_code < 500

        # The email-verification middleware buffers /mcp responses. Every response,
        # including the auth failures, must still deliver its complete body.
        import json

        import httpx

        from qscreener_mcp import oauth

        initialize = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        }
        accept = {"Accept": "application/json, text/event-stream"}

        def complete(response) -> None:
            assert response.content, "response body is empty"
            if "content-length" in response.headers:
                assert int(response.headers["content-length"]) == len(response.content)

        missing = client.post("/mcp", json=initialize, headers=accept)
        assert missing.status_code == 401
        complete(missing)
        assert missing.json()["error"] == "invalid_token"

        real_client = httpx.AsyncClient
        detail = "Verify your email at https://qualityscreener.io/auth/verify-email, then retry"

        def backend(status: int, body: dict):
            def factory(*args, **kwargs):
                kwargs["transport"] = httpx.MockTransport(lambda request: httpx.Response(status, json=body))
                return real_client(*args, **kwargs)

            return factory

        auth = {**accept, "Authorization": "Bearer cli-token"}
        try:
            oauth.httpx.AsyncClient = backend(401, {"detail": "Invalid or expired CLI token."})
            invalid = client.post("/mcp", json=initialize, headers=auth)
            assert invalid.status_code == 401
            complete(invalid)

            oauth.httpx.AsyncClient = backend(403, {"detail": detail})
            unverified = client.post("/mcp", json=initialize, headers=auth)
            assert unverified.status_code == 403
            complete(unverified)
            assert unverified.json()["error_description"] == detail

            oauth.httpx.AsyncClient = backend(200, {"user_id": "user-1"})
            verified = client.post("/mcp", json=initialize, headers=auth)
            assert verified.status_code == 200
            complete(verified)
            assert "protocolVersion" in json.dumps(verified.json())
        finally:
            oauth.httpx.AsyncClient = real_client
