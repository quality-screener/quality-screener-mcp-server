"""Vercel Python entrypoint.

Exports a FastAPI ``app`` so Vercel’s Python / FastAPI preset loads this as a
single Function. The FastMCP streamable-HTTP Starlette app is mounted at ``/``,
which already serves ``/mcp``, ``/.well-known/*``, ``/authorize``, ``/token``,
``/register``, and ``/oauth/callback``. Docker and Railway keep using
``qscreener-mcp`` / ``mcp.run()`` and never import this file.

GET /mcp is answered with 405 Method Not Allowed. This server uses stateless
JSON responses and does not offer a Streamable HTTP SSE stream; a GET would
otherwise hold the serverless function until ``maxDuration``.
"""

from contextlib import asynccontextmanager

import json

from fastapi import FastAPI, Request
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from qscreener_mcp.oauth import begin_email_verification_capture, current_email_verification_detail
from qscreener_mcp.server import mcp


def _is_mcp_endpoint(path: str) -> bool:
    return path.rstrip("/") == "/mcp"


class EmailVerificationMiddleware:
    """Answer 403 with the backend's message when the token owner must verify their email.

    The MCP auth layer turns every rejected token into 401 invalid_token.
    load_access_token records a whoami 403 for unverified email on this request;
    only that case is rewritten. Every other failure stays 401.

    Pure ASGI on purpose: Starlette's BaseHTTPMiddleware runs the app in a child
    task, so a context variable set during token validation would not be visible here.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not _is_mcp_endpoint(scope.get("path", "")):
            await self.app(scope, receive, send)
            return

        begin_email_verification_capture()
        start: dict | None = None
        body = bytearray()

        async def capture(message):
            nonlocal start
            if message["type"] == "http.response.start":
                start = message
                return
            if message["type"] == "http.response.body":
                body.extend(message.get("body", b""))
                if message.get("more_body", False):
                    return
                detail = current_email_verification_detail()
                if start is not None and start["status"] == 401 and detail is not None:
                    await _send_verification_required(send, detail)
                    return
                if start is not None:
                    await send(start)
                # Earlier chunks were buffered above; send them together with this last one.
                await send({"type": "http.response.body", "body": bytes(body), "more_body": False})
                return
            await send(message)

        await self.app(scope, receive, capture)


async def _send_verification_required(send, detail: str) -> None:
    body = json.dumps({"error": "email_verification_required", "error_description": detail}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 403,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (
                    b"www-authenticate",
                    ('Bearer error="insufficient_scope", error_description="' + detail + '"').encode(),
                ),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class RejectMcpGetMiddleware(BaseHTTPMiddleware):
    """Reject Streamable HTTP GET/HEAD on /mcp so Vercel does not hold SSE."""

    async def dispatch(self, request: Request, call_next):
        if request.method in {"GET", "HEAD"} and _is_mcp_endpoint(request.url.path):
            body = b"" if request.method == "HEAD" else b"Method Not Allowed"
            return Response(
                content=body,
                status_code=405,
                headers={"Allow": "POST"},
                media_type="text/plain; charset=utf-8",
            )
        return await call_next(request)


@asynccontextmanager
async def _noop_lifespan(_app: Starlette):
    """Mounted-app lifespan must not call ``session_manager.run()`` a second time."""
    yield


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # streamable_http_app() lazily creates the session manager. The inner
    # Starlette lifespan is replaced with a no-op so only this context starts it.
    async with mcp.session_manager.run():
        yield


def create_app() -> FastAPI:
    """Build the FastAPI host that Vercel (and tests) import as ``app``."""
    inner = mcp.streamable_http_app()
    inner.router.lifespan_context = _noop_lifespan

    application = FastAPI(title="qscreener-mcp", lifespan=_lifespan)
    application.add_middleware(RejectMcpGetMiddleware)
    # Added last so it runs first and sees the auth layer's 401 on the way out.
    application.add_middleware(EmailVerificationMiddleware)
    application.mount("/", inner)
    return application


app = create_app()
