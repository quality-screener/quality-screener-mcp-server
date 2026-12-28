"""Standalone MCP server exposing qscreener operations as tools.

Runs in two transport modes, selected by ``QSCREENER_MCP_TRANSPORT``:

* ``stdio`` (default) — for a local agent (e.g. Claude Code) launching the
  server as a subprocess.  The bearer token is read from ``$QSCREENER_TOKEN``
  or ``~/.config/qscreener/credentials.json`` (written by
  ``qscreener auth login``).

* ``streamable-http`` — for remote deployments (Railway, Vercel, or any ASGI
  host).  Authentication is handled end-to-end via MCP OAuth 2.0: the MCP
  client discovers the authorization server, opens the user's browser once,
  and thereafter sends ``Authorization: Bearer <cli-token>`` automatically.
  No manual token copy-paste required.  HTTP mode is stateless
  (``stateless_http`` + JSON responses) so it survives serverless invocations.

Environment variables
---------------------
QSCREENER_API_URL         Backend API base URL (default http://localhost:8001)
QSCREENER_WEBSITE_URL     Web-app base URL for the OAuth browser redirect
                          (default http://localhost:3001)
QSCREENER_MCP_PUBLIC_URL  Publicly reachable base URL of this MCP server;
                          used as the OAuth issuer and callback URL
                          (default: ``https://$VERCEL_URL`` on Vercel, else
                          http://localhost:{PORT|QSCREENER_MCP_PORT|8080})
QSCREENER_OAUTH_SIGNING_KEY
                          HMAC key for signed OAuth state / codes / clients.
                          Required on Vercel; optional on a single process.
QSCREENER_TOKEN           Bearer-token override for stdio mode (optional)
QSCREENER_MCP_TRANSPORT   stdio | streamable-http | sse  (default stdio)
PORT / QSCREENER_MCP_PORT Bind port for HTTP transports (Railway sets PORT)
QSCREENER_MCP_HOST        Bind host for HTTP transports (default 0.0.0.0)
"""

import json
import os
from pathlib import Path
from typing import Any, Callable, Optional

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse

from qscreener_mcp.client import ApiClient, ApiError
from qscreener_mcp.constants import (
    CLI_TOKEN_HEADER,
    CONFIG_FILTER_KEYS,
    CREDENTIALS_FILENAME,
    DESCRIPTION_LIMIT,
    DEFAULT_API_URL,
    DEFAULT_CONFIG_DIR_PARTS,
    DEFAULT_MCP_HOST,
    DEFAULT_MCP_PORT,
    DEFAULT_TRANSPORT,
    DEFAULT_WEBSITE_URL,
    ENV_API_URL,
    ENV_CONFIG_DIR,
    ENV_MCP_HOST,
    ENV_MCP_PORT,
    ENV_MCP_PUBLIC_URL,
    ENV_MCP_TRANSPORT,
    ENV_PLATFORM_PORT,
    ENV_TOKEN,
    ENV_VERCEL_URL,
    ENV_WEBSITE_URL,
    NOT_AUTHENTICATED,
    OAUTH_FAILURE_HTML,
    SCORING_UNIVERSE_CONFIG_KEY,
    SCORING_UNIVERSE_KEYS,
    USD_MARKET_CAP_KEYS,
    USD_PER_BILLION,
    Tool,
)
from qscreener_mcp.oauth import StobotOAuthProvider, store_auth_code

# ------------------------------------------------------------------ #
# Configuration — resolved at import time from environment variables  #
# ------------------------------------------------------------------ #

_API_URL: str = os.environ.get(ENV_API_URL, DEFAULT_API_URL).rstrip("/")
_WEBSITE_URL: str = os.environ.get(ENV_WEBSITE_URL, DEFAULT_WEBSITE_URL).rstrip("/")
# Resolve bind host early so FastMCP's constructor sees the real value and does not
# auto-enable localhost-only DNS rebinding protection when we are binding to 0.0.0.0.
_MCP_HOST: str = os.environ.get(ENV_MCP_HOST, DEFAULT_MCP_HOST)


def _port() -> str:
    """Return the bind port; the platform's PORT wins over the explicit override."""
    return os.environ.get(ENV_PLATFORM_PORT) or os.environ.get(ENV_MCP_PORT) or DEFAULT_MCP_PORT


def _public_url() -> str:
    """Public base URL used as the OAuth issuer and callback prefix.

    Precedence: ``QSCREENER_MCP_PUBLIC_URL`` → ``https://$VERCEL_URL`` (preview
    deploys) → ``http://localhost:{port}``.
    """
    if configured := os.environ.get(ENV_MCP_PUBLIC_URL):
        return configured.rstrip("/")
    vercel = (os.environ.get(ENV_VERCEL_URL) or "").strip().rstrip("/")
    if vercel:
        if vercel.startswith("http://") or vercel.startswith("https://"):
            return vercel
        return f"https://{vercel}"
    return f"http://localhost:{_port()}"


_PUBLIC_URL: str = _public_url()

# ------------------------------------------------------------------ #
# OAuth provider + FastMCP instance                                   #
# ------------------------------------------------------------------ #

_oauth = StobotOAuthProvider(
    api_url=_API_URL,
    website_url=_WEBSITE_URL,
    mcp_public_url=_PUBLIC_URL,
)

mcp = FastMCP(
    "qscreener",
    host=_MCP_HOST,
    json_response=True,
    stateless_http=True,
    auth_server_provider=_oauth,
    auth=AuthSettings(
        issuer_url=f"{_PUBLIC_URL}/",
        resource_server_url=_PUBLIC_URL,
        client_registration_options=ClientRegistrationOptions(enabled=True),
    ),
)


def http_app():
    """Return the streamable-HTTP ASGI app (MCP at ``/mcp`` plus OAuth routes).

    Used by the Vercel entrypoint. Docker / Railway still call ``mcp.run()``.
    """
    return mcp.streamable_http_app()

# ------------------------------------------------------------------ #
# OAuth browser-callback route                                         #
# ------------------------------------------------------------------ #


@mcp.custom_route("/oauth/callback", methods=["GET"])
async def _oauth_callback(request: Request) -> RedirectResponse | HTMLResponse:
    """Receive the CLI token from the web app and redirect the MCP client."""
    state = request.query_params.get("state")
    token = request.query_params.get("token")

    if not state or not token:
        return HTMLResponse(OAUTH_FAILURE_HTML, status_code=400)

    redirect_url = store_auth_code(internal_state=state, cli_token=token)
    if redirect_url is None:
        return HTMLResponse(OAUTH_FAILURE_HTML, status_code=400)

    return RedirectResponse(redirect_url, status_code=302)


# ------------------------------------------------------------------ #
# Bearer-token helpers                                                 #
# ------------------------------------------------------------------ #


def _bearer_token() -> Optional[str]:
    """Resolve the CLI bearer token for the current call.

    Precedence: HTTP request header → ``$QSCREENER_TOKEN`` env var →
    ``~/.config/qscreener/credentials.json`` (stdio mode).
    """
    # 1. Active HTTP request (set by FastMCP auth middleware or sent manually)
    try:
        headers = mcp.get_context().request_context.request.headers
        if t := headers.get(CLI_TOKEN_HEADER):
            return t.strip() or None
        if auth := headers.get("authorization", ""):
            if auth.lower().startswith("bearer "):
                return auth[len("bearer "):].strip() or None
    except Exception:  # noqa: BLE001 - no active request (stdio) or no context
        pass

    # 2. Env var override (convenient for CI / local dev)
    if t := os.environ.get(ENV_TOKEN):
        return t

    # 3. Credentials file written by `qscreener auth login`
    config_dir = Path(os.environ.get(ENV_CONFIG_DIR, Path.home().joinpath(*DEFAULT_CONFIG_DIR_PARTS)))
    try:
        return json.loads((config_dir / CREDENTIALS_FILENAME).read_text()).get("token")
    except Exception:  # noqa: BLE001
        return None


def _guard(fn: Callable[[ApiClient], Any], *, tool: Tool) -> Any:
    """Run ``fn`` with an authenticated ApiClient; return an error dict on failure.

    Args:
        fn: Callable invoked with the client.
        tool: The calling tool, reported to the backend for usage analytics.
            Passed explicitly because every call site hands ``fn`` in as an
            anonymous lambda, so the name cannot be inferred from it.
    """
    token = _bearer_token()
    if not token:
        return dict(NOT_AUTHENTICATED)
    client = ApiClient(api_url=_API_URL, token=token, tool=tool)
    try:
        result = fn(client)
        return result if result is not None else {"status": "ok"}
    except ApiError as exc:
        return {"error": str(exc)}


# ------------------------------------------------------------------ #
# MCP tools                                                            #
# ------------------------------------------------------------------ #
#
# Every tool carries MCP tool annotations (hints for clients / directories):
# all tools reach out to the backend REST API, so ``openWorldHint=True``
# everywhere. ``_readonly`` covers the majority of tools, which only read;
# the handful that write pass ``ToolAnnotations`` explicitly with the right
# ``destructiveHint`` / ``idempotentHint``.


def _readonly(title: str) -> ToolAnnotations:
    """Annotations for a tool that only reads from the backend API (no writes)."""
    return ToolAnnotations(title=title, readOnlyHint=True, openWorldHint=True)


@mcp.tool(annotations=_readonly("Auth status"))
def auth_status() -> dict:
    """Report whether a CLI token is present and which user it authenticates as."""
    if not _bearer_token():
        return {"signed_in": False, "hint": "Connect via an MCP client to trigger OAuth login."}
    return _guard(lambda c: c.get("/v1/cli/auth/whoami"), tool=Tool.AUTH_STATUS)


@mcp.tool(annotations=_readonly("API health"))
def health() -> dict:
    """Check API and database health."""
    return _guard(lambda c: c.get("/health"), tool=Tool.HEALTH)


@mcp.tool(annotations=_readonly("Account profile"))
def account_profile() -> dict:
    """Return the signed-in user's profile (email, username, organization)."""
    return _guard(lambda c: c.get("/v1/auth/profile"), tool=Tool.ACCOUNT_PROFILE)


def _clean(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def _slim_score_rows(resp: Any, full_rows: bool = False) -> Any:
    """Shrink score-list responses for MCP consumption (payload shaping, not business logic).

    The backend embeds each keeper's duplicate cross-listings as FULL score rows (all ~126
    metric fields plus a 1-2 KB ``description`` each) to power the frontend's expandable-rows
    feature. Measured on a 40-ticker ``scores_for_tickers`` call this is ~74% of a ~690 KB
    payload — enough to blow MCP client limits and slow batch requests to timeout. LLM
    consumers only need to know which duplicate tickers exist, so by default:

      * ``duplicates`` collapses from a list of full rows to a list of ticker strings, and
      * ``description`` is truncated to the first ``DESCRIPTION_LIMIT`` characters.

    Error dicts and non-list payloads pass through untouched. Pass ``full_rows=True`` to get
    the unmodified backend response.
    """
    if full_rows or not isinstance(resp, dict) or not isinstance(resp.get("data"), list):
        return resp
    for row in resp["data"]:
        if not isinstance(row, dict):
            continue
        dups = row.get("duplicates")
        if isinstance(dups, list) and dups and isinstance(dups[0], dict):
            row["duplicates"] = [d.get("ticker") for d in dups if isinstance(d, dict)]
        desc = row.get("description")
        if isinstance(desc, str) and len(desc) > DESCRIPTION_LIMIT:
            row["description"] = desc[:DESCRIPTION_LIMIT] + "…"
    return resp


def _use_overall_rank(resp: Any, full_rows: bool = False) -> Any:
    """Make ``rank`` the company's place among all scored companies (payload shaping).

    The backend numbers the rows of each response, so a lookup of one ticker always said
    ``rank: 1``. The overall rank is in the newest ``score_history`` point, which holds the
    default score. It is used only when that point has the score shown in the row; otherwise
    (saved scoring system, second listing, no history) ``rank`` is ``None``.

    Error dicts, non-list payloads and ``full_rows=True`` pass through untouched.
    """
    if full_rows or not isinstance(resp, dict) or not isinstance(resp.get("data"), list):
        return resp
    for row in resp["data"]:
        if not isinstance(row, dict):
            continue
        history = row.get("score_history") or [{}]
        latest, score = history[-1], row.get("score")
        current = score is not None and latest.get("score") == score and not row.get("duplicate_of")
        row["rank"] = latest.get("rank") if current else None
    return resp


def _filters(
    *,
    ticker: Optional[str] = None,
    sectors: Optional[list[str]] = None,
    industries: Optional[list[str]] = None,
    regions: Optional[list[str]] = None,
    countries: Optional[list[str]] = None,
    currencies: Optional[list[str]] = None,
    exchanges: Optional[list[str]] = None,
    min_score: Optional[float] = None,
    max_score: Optional[float] = None,
    min_market_cap: Optional[float] = None,
    max_market_cap: Optional[float] = None,
) -> dict[str, Any]:
    return _clean({
        "ticker": ticker,
        "sectors": sectors or None,
        "industries": industries or None,
        "regions": regions or None,
        "countries": countries or None,
        "currencies": currencies or None,
        "exchanges": exchanges or None,
        "min_score": min_score,
        "max_score": max_score,
        "min_market_cap": min_market_cap,
        "max_market_cap": max_market_cap,
    })


def _first_present(d: dict[str, Any], *keys: str) -> Any:
    """Return the value of the first key present with a non-null value, else ``None``."""
    for key in keys:
        if d.get(key) is not None:
            return d[key]
    return None


def _winsorize_percentile(raw: Any) -> int:
    """Coerce a loose/legacy winsorize value to a 1-10 percentile (default 5).

    Accepts the canonical integer percentile, or the legacy ``winsorize: true``
    boolean flag (which just means "apply winsorization" → default percentile).
    """
    if isinstance(raw, bool):  # legacy boolean flag — no percentile encoded
        return 5
    if isinstance(raw, (int, float)) and 1 <= raw <= 10:
        return int(raw)
    return 5


def _fold_usd_market_caps(block: dict[str, Any], fallback: Optional[dict[str, Any]] = None) -> None:
    """Rescale ``*_market_cap_usd`` keys onto the canonical billions keys, in place.

    The tools expose market caps in USD; a config's filter blocks store them in billions.
    An explicit canonical value always wins, and the USD variant is removed either way —
    the backend ignores unrecognized filter keys, so leaving one behind silently widens the
    block back to the full universe.

    Args:
        block: The filter block to rewrite in place.
        fallback: Optional dict to source a USD value from when the block has none — used
            for the result filters, where a caller may leave the key at the config's top
            level.
    """
    for usd_key, canonical_key in USD_MARKET_CAP_KEYS.items():
        usd_value = _first_present(block, usd_key)
        if usd_value is None and fallback is not None:
            usd_value = _first_present(fallback, usd_key)
        block.pop(usd_key, None)
        if block.get(canonical_key) is not None:
            continue
        if isinstance(usd_value, (int, float)) and not isinstance(usd_value, bool):
            block[canonical_key] = usd_value / USD_PER_BILLION


def _scoring_universe_block(raw: Any) -> dict[str, Any]:
    """Reshape a loose stage-1 scoring-universe block onto the backend's contract.

    Stage 1 defines the peer group each company is scored against, so it accepts only keys
    that can describe a population before any score exists (``SCORING_UNIVERSE_KEYS``).
    Anything else — ``min_score``, ``max_score``, ``ticker``, ``tickers``, ``search`` — is a
    stage-2 result filter and is not silently accepted here; ``score_compute`` rejects those
    with a message naming the right stage rather than dropping them.

    Args:
        raw: The caller-supplied universe block, possibly loosely shaped or not a dict.

    Returns:
        A canonical stage-1 block with market caps in billions, empty values removed.
    """
    if not isinstance(raw, dict):
        return {}
    block = {k: v for k, v in raw.items() if k in SCORING_UNIVERSE_KEYS or k in USD_MARKET_CAP_KEYS}
    _fold_usd_market_caps(block)
    return {k: v for k, v in block.items() if v is not None and v != []}


def normalize_config(config: dict[str, Any]) -> dict[str, Any]:
    """Reshape a loose CustomScoreConfig dict onto the canonical backend contract.

    The score builder in the web app — and the backend that renders a shared screen —
    expect camelCase scoring parameters plus a nested ``filters`` block. Callers
    (notably an LLM) may instead emit snake_case keys, the legacy
    ``winsorize``/``zScore`` boolean flags, or filter keys at the top level. This maps
    any such input onto the canonical shape so shared screens and saved systems always
    render. ``groups`` pass through unchanged; the backend validates their content and
    rejects a genuinely malformed config with a 422.

    Market caps are the one filter whose unit differs between the tools (USD) and a
    config's ``filters`` block (billions), so ``min_market_cap_usd``/``max_market_cap_usd``
    are rescaled onto ``min_market_cap``/``max_market_cap`` rather than copied across.

    Args:
        config: The caller-supplied configuration (possibly loosely shaped).

    Returns:
        A canonical CustomScoreConfig dict: camelCase parameters, nested ``filters``.
    """
    if not isinstance(config, dict):
        return config

    missing = _first_present(config, "missingDataPercentile", "missing_data_percentile")
    normalized: dict[str, Any] = {
        "name": config.get("name") or "Custom Screen",
        "winsorizePercentile": _winsorize_percentile(
            _first_present(config, "winsorizePercentile", "winsorize_percentile", "winsorize")
        ),
        "missingDataPercentile": missing if missing is not None else 0.25,
        "normalizeGroupZScores": bool(
            _first_present(config, "normalizeGroupZScores", "normalize_group_z_scores", "zScore", "z_score")
        ),
        "includeDuplicatesInScoring": bool(
            _first_present(config, "includeDuplicatesInScoring", "include_duplicates_in_scoring")
        ),
    }
    if "groups" in config:
        normalized["groups"] = config["groups"]

    # Fold filters — nested under ``filters`` or scattered at the top level — into a
    # single nested block, preferring an explicit nested value on any conflict.
    filters: dict[str, Any] = dict(config.get("filters") or {})
    for key in CONFIG_FILTER_KEYS:
        if key in config and key not in filters:
            filters[key] = config[key]

    # Ticker symbols are canonically uppercase everywhere else (the API matches on
    # UPPER(ticker), the web builder upper-cases on input), so a shared screen should
    # render them that way too.
    if isinstance(filters.get("tickers"), list):
        filters["tickers"] = [str(t).strip().upper() for t in filters["tickers"] if str(t).strip()]

    # Fold the USD-denominated market-cap variants onto the canonical billions key,
    # wherever the caller put them. An explicit canonical value always wins.
    _fold_usd_market_caps(filters, fallback=config)

    if filters:
        normalized["filters"] = filters

    # Stage 1 — the scoring universe. Carried through on every call site: dropping it here
    # would make the field unreachable from score_compute and would silently strip the peer
    # group from a screen an agent saves or shares.
    universe = _scoring_universe_block(
        _first_present(
            config,
            SCORING_UNIVERSE_CONFIG_KEY,
            "scoring_universe_filters",
            "scoring_universe",
        )
    )
    if universe:
        normalized[SCORING_UNIVERSE_CONFIG_KEY] = universe

    return normalized


@mcp.tool(annotations=_readonly("List scored tickers"))
def scores_list(
    ticker: Optional[str] = None,
    sectors: Optional[list[str]] = None,
    industries: Optional[list[str]] = None,
    countries: Optional[list[str]] = None,
    currencies: Optional[list[str]] = None,
    exchanges: Optional[list[str]] = None,
    min_score: Optional[float] = None,
    max_score: Optional[float] = None,
    min_market_cap_usd: Optional[float] = None,
    max_market_cap_usd: Optional[float] = None,
    sort_by: str = "quality_score",
    sort_order: str = "desc",
    offset: int = 0,
    limit: int = 50,
    include_duplicates: bool = False,
    full_rows: bool = False,
) -> dict:
    """List scored tickers with optional filters. Market caps are in USD.

    The universe is ≈40,000 companies across 100+ countries and 67 exchanges. Results are for informational purposes only and are not investment advice.

    Rows are slimmed for MCP by default (``duplicates`` as ticker strings, ``description``
    truncated); pass ``full_rows=True`` for the raw backend payload.
    """
    body = _filters(
        ticker=ticker, sectors=sectors, industries=industries, countries=countries,
        currencies=currencies, exchanges=exchanges, min_score=min_score, max_score=max_score,
        min_market_cap=min_market_cap_usd, max_market_cap=max_market_cap_usd,
    )
    params = {
        "offset": offset, "limit": limit,
        "include_duplicates": str(include_duplicates).lower(),
        "sort_by": sort_by, "sort_order": sort_order,
    }
    return _slim_score_rows(_guard(lambda c: c.post("/v1/scores/list", params=params, json=body), tool=Tool.SCORES_LIST), full_rows)


@mcp.tool(annotations=_readonly("Top tickers by score"))
def scores_top(limit: int = 20) -> dict:
    """Return the top tickers by quality score as a {ticker: score} map."""
    return _guard(lambda c: c.get("/v1/scores/", params={"limit": limit}), tool=Tool.SCORES_TOP)


@mcp.tool(annotations=_readonly("Show ticker score"))
def scores_show(ticker: str, full_rows: bool = False) -> dict:
    """Return the score row for a single ticker (exact symbol, e.g. "AAPL" or "ASML.AS").

    ``data`` is empty when the ticker is unknown: use ``tickers_search`` to find a symbol by
    company name. ``rank`` is the place among all scored companies (1 = best), null for a
    second listing of a company (see ``duplicate_of``).

    The row is slimmed for MCP by default (``duplicates`` as ticker strings, ``description``
    truncated); pass ``full_rows=True`` for the raw backend payload, where ``rank`` is only
    the position in the response.
    """
    # ``tickers`` is an exact match. The ``ticker`` filter is a text search over symbols and
    # company names sorted by score, so "T" returned five other companies instead of AT&T.
    body = {"tickers": [ticker.strip().upper()]}
    params = {"limit": 1, "include_duplicates": "true"}
    resp = _guard(lambda c: c.post("/v1/scores/list", params=params, json=body), tool=Tool.SCORES_SHOW)
    return _slim_score_rows(_use_overall_rank(resp, full_rows), full_rows)


@mcp.tool(annotations=_readonly("Scores for tickers"))
def scores_for_tickers(
    tickers: list[str],
    scoring_system_id: Optional[int] = None,
    full_rows: bool = False,
) -> dict:
    """Return current scores for a specific list of tickers.

    Looks up the latest score for each requested ticker under the default quality
    score, or under a saved scoring system when ``scoring_system_id`` is given (which
    requires being signed in and owning that system). Tickers with no score are
    omitted from the response. Results are sorted by quality score descending.

    ``rank`` is the place among all scored companies under the default score (1 = best). It is
    null under a saved scoring system and for a second listing of a company.

    Rows are slimmed for MCP by default (``duplicates`` as ticker strings, ``description``
    truncated); pass ``full_rows=True`` for the raw backend payload, where ``rank`` is only
    the position in the response.

    Args:
        tickers: Exact ticker symbols to score (e.g. ["AAPL", "MSFT", "ASML.AS"]).
        scoring_system_id: Optional saved scoring-system id; omit for default scoring.
        full_rows: Return unmodified rows (embedded duplicate rows, full descriptions).

    Returns:
        dict: A ScoreListResponse with ``data`` (one row per found ticker),
        ``pagination`` (``total_count`` = number found), and ``aggregates``.
    """
    body = _clean({
        "tickers": [t.upper() for t in tickers],
        "scoring_system_id": scoring_system_id,
    })
    resp = _guard(lambda c: c.post("/v1/scores/by-tickers", json=body), tool=Tool.SCORES_FOR_TICKERS)
    return _slim_score_rows(_use_overall_rank(resp, full_rows), full_rows)


@mcp.tool(annotations=_readonly("Score statistics"))
def scores_statistics(
    sectors: Optional[list[str]] = None,
    min_score: Optional[float] = None,
    max_score: Optional[float] = None,
    min_market_cap_usd: Optional[float] = None,
    max_market_cap_usd: Optional[float] = None,
) -> dict:
    """Return min/max/average score statistics for a filtered universe."""
    body = _filters(
        sectors=sectors, min_score=min_score, max_score=max_score,
        min_market_cap=min_market_cap_usd, max_market_cap=max_market_cap_usd,
    )
    return _guard(lambda c: c.post("/v1/scores/statistics", json=body), tool=Tool.SCORES_STATISTICS)


@mcp.tool(annotations=_readonly("Aggregated market cap"))
def scores_market_cap(sectors: Optional[list[str]] = None, min_score: Optional[float] = None) -> dict:
    """Return aggregated total market cap (USD) for a filtered universe."""
    body = _filters(sectors=sectors, min_score=min_score)
    return _guard(lambda c: c.post("/v1/scores/total-market-cap", json=body), tool=Tool.SCORES_MARKET_CAP)


@mcp.tool(annotations=_readonly("Compute custom score"))
def score_compute(
    config: dict,
    scoring_universe: Optional[dict] = None,
    sectors: Optional[list[str]] = None,
    industries: Optional[list[str]] = None,
    regions: Optional[list[str]] = None,
    countries: Optional[list[str]] = None,
    currencies: Optional[list[str]] = None,
    exchanges: Optional[list[str]] = None,
    min_market_cap_usd: Optional[float] = None,
    max_market_cap_usd: Optional[float] = None,
    sort_by: str = "quality_score",
    sort_order: str = "desc",
    offset: int = 0,
    limit: int = 50,
    include_duplicates: bool = False,
) -> dict:
    """Compute custom scores from a CustomScoreConfig, scored against a chosen peer group.

    Results are for informational purposes only and are not investment advice.

    The ``config`` is a CustomScoreConfig: weighted metric ``groups`` (each with weighted
    ``metrics``) plus scoring parameters ``winsorizePercentile`` (1-10), ``missingDataPercentile``
    (0.1-0.5), ``normalizeGroupZScores`` and ``includeDuplicatesInScoring`` (booleans). Loose
    inputs (snake_case keys, legacy ``winsorize``/``zScore`` flags) are normalized automatically.

    **Scoring happens in two stages, and they answer different questions.**

    **Stage 1 — ``scoring_universe``: who is in the peer group.** Quality scores are
    relative: each company is winsorized and z-scored against a population. Narrowing this
    changes every score and can reorder the list. Accepts ``sectors``, ``industries``,
    ``regions``, ``countries``, ``currencies``, ``exchanges``, ``min_market_cap_usd`` and
    ``max_market_cap_usd``. Omit it to score against the whole universe.

    **Stage 2 — the filter arguments below: which rows come back.** Applied after scoring,
    so they never change a score. They accept the same keys as stage 1, so any filter can be
    asked either way. OR logic within a filter, AND across filters.

    So "best European tech judged against European tech" is
    ``scoring_universe={"sectors": ["Technology"], "regions": ["Europe"]}``, while "best
    European tech judged against the world" is ``sectors=["Technology"], regions=[...]`` as
    stage-2 arguments. The response's ``scoring_universe`` field reports the peer group and
    its size — scores computed against different peer groups are not comparable, so do not
    mix them in one table.

    Two things do not fit the split cleanly, and both are deliberate:

    - ``min_market_cap_usd`` as a stage-2 argument **also** floors the scoring population
      (a long-standing backend behaviour). Set ``min_market_cap_usd`` inside
      ``scoring_universe`` to control the peer group explicitly; it overrides the stage-2
      floor. ``max_market_cap_usd`` filters rows only unless set in ``scoring_universe``.
    - ``min_score``/``max_score``/``ticker``/``tickers`` cannot appear in
      ``scoring_universe``: the first two filter on the scores being computed, the rest
      select rows. Passing them there returns an error rather than being ignored.

    A nested ``config['filters']`` block is saved-screen state, persisted by
    ``screen_share``/``systems_create``/``systems_update`` so a screen restores its view.
    Passing a saved config here applies that block as stage-2 filters (an explicit argument
    below wins), matching what the web app does — it never defines the peer group.
    """
    universe = dict(config.get(SCORING_UNIVERSE_CONFIG_KEY) or {}) if isinstance(config, dict) else {}
    if scoring_universe:
        universe.update(scoring_universe)
    rejected = sorted(
        k for k in universe
        if k not in SCORING_UNIVERSE_KEYS and k not in USD_MARKET_CAP_KEYS
    )
    if rejected:
        return {
            "error": (
                f"{', '.join(rejected)} cannot define the scoring universe. "
                f"Stage 1 accepts {', '.join(SCORING_UNIVERSE_KEYS)} "
                "(market caps also as min_market_cap_usd/max_market_cap_usd). "
                "min_score/max_score/ticker/tickers filter already-computed scores — "
                "pass them as stage-2 arguments instead."
            )
        }

    normalized = normalize_config({**config, SCORING_UNIVERSE_CONFIG_KEY: universe} if universe else config)

    # A saved screen's ``filters`` block is inert on this endpoint, so fold it into the
    # stage-2 request filters instead of dropping it — the web app does the same. Config
    # market caps are in billions; the request's are in USD.
    saved = normalized.get("filters") or {}
    saved_min_cap = saved.get("min_market_cap")
    saved_max_cap = saved.get("max_market_cap")
    body = {
        "score_request": {"config": normalized},
        "filters": _filters(
            sectors=sectors or saved.get("sectors"),
            industries=industries or saved.get("industries"),
            regions=regions or saved.get("regions"),
            countries=countries or saved.get("countries"),
            currencies=currencies or saved.get("currencies"),
            exchanges=exchanges or saved.get("exchanges"),
            min_score=saved.get("min_score"),
            max_score=saved.get("max_score"),
            ticker=saved.get("ticker"),
            min_market_cap=(
                min_market_cap_usd
                if min_market_cap_usd is not None
                else (saved_min_cap * USD_PER_BILLION if saved_min_cap is not None else None)
            ),
            max_market_cap=(
                max_market_cap_usd
                if max_market_cap_usd is not None
                else (saved_max_cap * USD_PER_BILLION if saved_max_cap is not None else None)
            ),
        ),
    }
    params = {
        "offset": offset, "limit": limit,
        "include_duplicates": str(include_duplicates).lower(),
        "sort_by": sort_by, "sort_order": sort_order,
    }
    return _guard(lambda c: c.post("/v1/scores/custom", params=params, json=body), tool=Tool.SCORE_COMPUTE)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Share screen link",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,  # content-addressed: identical config returns the same link
        openWorldHint=True,
    )
)
def screen_share(config: dict) -> dict:
    """Create a shareable link for a screen (CustomScoreConfig) and return its URL.

    Persists the screen configuration and returns a short, public link that can be
    copy-pasted to anyone — recipients open it to view and load the exact screen.
    The link is content-addressed: sharing an identical config returns the same URL
    instead of creating a duplicate.

    Args:
        config: The complete CustomScoreConfig to share — weighted metric ``groups``,
            scoring parameters (``winsorizePercentile``, ``missingDataPercentile``,
            ``normalizeGroupZScores``, ``includeDuplicatesInScoring``), and an optional
            nested ``filters`` block. Loose inputs (snake_case keys, legacy
            ``winsorize``/``zScore`` flags, or top-level filter keys) are normalized to
            this shape so the shared link always renders.

    Returns:
        dict with ``url`` (the shareable link to copy-paste), ``slug`` (the short
        identifier), ``created`` (True if newly created, False if an identical
        screen already existed), and ``view_count``.
    """
    def call(c: ApiClient) -> dict:
        resp = c.post("/v1/screens", json={"config": normalize_config(config)})
        slug = resp.get("slug") if isinstance(resp, dict) else None
        if not slug:
            return resp
        return {
            "url": f"{_WEBSITE_URL}/s/{slug}",
            "slug": slug,
            "created": resp.get("created", False),
            "view_count": resp.get("view_count", 0),
        }
    return _guard(call, tool=Tool.SCREEN_SHARE)


@mcp.tool(annotations=_readonly("List filter values"))
def filters_list() -> dict:
    """Return available filter values (sectors, industries, countries, currencies, exchanges)."""
    return _guard(lambda c: c.get("/v1/filters/values"), tool=Tool.FILTERS_LIST)


@mcp.tool(annotations=_readonly("List tickers"))
def tickers_list(limit: Optional[int] = None) -> dict:
    """Return available tickers, optionally truncated to ``limit``."""
    def call(c: ApiClient) -> dict:
        data = c.get("/v1/tickers/")
        tickers = data.get("tickers", []) if isinstance(data, dict) else []
        if limit is not None:
            tickers = tickers[:limit]
        return {"tickers": tickers, "count": len(tickers)}
    return _guard(call, tool=Tool.TICKERS_LIST)


@mcp.tool(annotations=_readonly("Search tickers"))
def tickers_search(query: str) -> dict:
    """Search available tickers by case-insensitive substring."""
    def call(c: ApiClient) -> dict:
        data = c.get("/v1/tickers/")
        tickers = data.get("tickers", []) if isinstance(data, dict) else []
        needle = query.upper()
        matches = [t for t in tickers if needle in t.upper()]
        return {"tickers": matches, "count": len(matches)}
    return _guard(call, tool=Tool.TICKERS_SEARCH)


@mcp.tool(annotations=_readonly("Ticker score history"))
def history_ticker(
    ticker: str,
    start: Optional[str] = None,
    end: Optional[str] = None,
    scoring_system_id: Optional[int] = None,
) -> dict:
    """Return score history for a single ticker (dates: YYYY-MM-DD)."""
    params = _clean({"start_date": start, "end_date": end, "scoring_system_id": scoring_system_id})
    return _guard(lambda c: c.get(f"/v1/scores/history/{ticker.upper()}", params=params), tool=Tool.HISTORY_TICKER)


@mcp.tool(annotations=_readonly("Batch score history"))
def history_batch(
    tickers: list[str],
    start: Optional[str] = None,
    end: Optional[str] = None,
    scoring_system_id: Optional[int] = None,
) -> dict:
    """Return score history for several tickers at once."""
    body = _clean({
        "tickers": [t.upper() for t in tickers],
        "start_date": start,
        "end_date": end,
        "scoring_system_id": scoring_system_id,
    })
    return _guard(lambda c: c.post("/v1/scores/history/batch", json=body), tool=Tool.HISTORY_BATCH)


@mcp.tool(annotations=_readonly("Top tickers history"))
def history_top(top: int = 10, scoring_system_id: Optional[int] = None) -> dict:
    """Fetch the top-N tickers and return their score history."""
    def call(c: ApiClient) -> dict:
        top_scores = c.get("/v1/scores/", params={"limit": top})
        symbols = list((top_scores or {}).keys())
        if not symbols:
            return {"results": []}
        body = _clean({"tickers": symbols, "scoring_system_id": scoring_system_id})
        return c.post("/v1/scores/history/batch", json=body)
    return _guard(call, tool=Tool.HISTORY_TOP)


@mcp.tool(annotations=_readonly("List scoring systems"))
def systems_list() -> dict:
    """List the user's saved scoring systems."""
    return _guard(lambda c: c.get("/v1/user/scores"), tool=Tool.SYSTEMS_LIST)


@mcp.tool(annotations=_readonly("Show scoring system"))
def systems_show(system_id: int) -> dict:
    """Show a saved scoring system by ID."""
    return _guard(lambda c: c.get(f"/v1/user/scores/{system_id}"), tool=Tool.SYSTEMS_SHOW)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Create scoring system",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,  # each call creates a new saved system
        openWorldHint=True,
    )
)
def systems_create(name: str, config: dict, description: Optional[str] = None) -> dict:
    """Create a saved scoring system from a config object."""
    return _guard(lambda c: c.post("/v1/user/scores", json=_clean({"name": name, "description": description, "config": normalize_config(config)})), tool=Tool.SYSTEMS_CREATE)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Update scoring system",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,  # re-applying the same update yields the same state
        openWorldHint=True,
    )
)
def systems_update(
    system_id: int,
    name: Optional[str] = None,
    config: Optional[dict] = None,
    description: Optional[str] = None,
) -> dict:
    """Update a saved scoring system."""
    normalized = normalize_config(config) if config is not None else None
    return _guard(lambda c: c.put(f"/v1/user/scores/{system_id}", json=_clean({"name": name, "description": description, "config": normalized})), tool=Tool.SYSTEMS_UPDATE)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Delete scoring system",
        readOnlyHint=False,
        destructiveHint=True,  # permanently removes a saved system
        idempotentHint=True,
        openWorldHint=True,
    )
)
def systems_delete(system_id: int) -> dict:
    """Delete a saved scoring system."""
    return _guard(lambda c: c.delete(f"/v1/user/scores/{system_id}"), tool=Tool.SYSTEMS_DELETE)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Apply scoring system",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,  # increments the system's usage count each call
        openWorldHint=True,
    )
)
def systems_apply(system_id: int) -> dict:
    """Apply a saved scoring system (increments its usage count)."""
    return _guard(lambda c: c.post(f"/v1/user/scores/{system_id}/apply"), tool=Tool.SYSTEMS_APPLY)


# ------------------------------------------------------------------ #
# Entry point                                                          #
# ------------------------------------------------------------------ #

def main() -> None:
    """Console-script entry point.

    Transport is selected by ``QSCREENER_MCP_TRANSPORT`` (default ``stdio``).
    For HTTP transports the server binds to ``QSCREENER_MCP_HOST``
    (default ``0.0.0.0``) and ``$PORT`` / ``QSCREENER_MCP_PORT``
    (default ``8080``), serving MCP at ``/mcp`` and OAuth at standard paths.
    The same ASGI app is exported for Vercel via :func:`http_app`.
    """
    transport = os.environ.get(ENV_MCP_TRANSPORT, DEFAULT_TRANSPORT).strip().lower()
    if transport == DEFAULT_TRANSPORT:
        mcp.run()
        return
    if transport not in {"streamable-http", "sse"}:
        raise SystemExit(
            f"Unsupported QSCREENER_MCP_TRANSPORT {transport!r}; "
            "use 'stdio', 'streamable-http', or 'sse'."
        )
    mcp.settings.port = int(_port())
    mcp.run(transport=transport)


if __name__ == "__main__":
    main()
