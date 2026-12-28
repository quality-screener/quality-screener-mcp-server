"""Tests for MCP payload slimming of score-list responses (_slim_score_rows)."""

from typing import Any

from qscreener_mcp import server
from qscreener_mcp.constants import DESCRIPTION_LIMIT


def _score_response() -> dict[str, Any]:
    """Build a backend-shaped score response with embedded duplicate rows.

    Returns:
        A ScoreListResponse-like dict with one keeper row carrying two full
        duplicate rows and a long description.
    """
    long_desc = "x" * 2000
    return {
        "data": [
            {
                "ticker": "GOOGL",
                "score": 1.41,
                "description": long_desc,
                "duplicates": [
                    {"ticker": "GOOG", "score": 1.41, "description": long_desc},
                    {"ticker": "ABEA.DE", "score": 1.40, "description": long_desc},
                ],
            },
            {"ticker": "AAPL", "score": 1.73, "description": "short", "duplicates": None},
        ],
        "pagination": {"total_count": 2},
    }


def test_slim_collapses_duplicates_to_tickers_and_truncates_description() -> None:
    """Default slimming replaces embedded rows with ticker strings and clips descriptions."""
    resp = server._slim_score_rows(_score_response())

    row = resp["data"][0]
    assert row["duplicates"] == ["GOOG", "ABEA.DE"]
    assert len(row["description"]) == DESCRIPTION_LIMIT + 1  # + ellipsis
    assert row["description"].endswith("…")
    # short descriptions and None duplicates pass through untouched
    assert resp["data"][1]["description"] == "short"
    assert resp["data"][1]["duplicates"] is None
    # non-row keys untouched
    assert resp["pagination"] == {"total_count": 2}


def test_slim_full_rows_returns_payload_unmodified() -> None:
    """full_rows=True must leave the backend payload byte-identical."""
    original = _score_response()
    resp = server._slim_score_rows(_score_response(), full_rows=True)

    assert resp == original


def test_slim_passes_through_error_and_non_list_payloads() -> None:
    """Error dicts and unexpected shapes are returned untouched."""
    assert server._slim_score_rows({"error": "boom"}) == {"error": "boom"}
    assert server._slim_score_rows({"data": "not-a-list"}) == {"data": "not-a-list"}
    assert server._slim_score_rows(None) is None


def _ranked_row(ticker: str, position: int, score: float, history: list[dict[str, Any]] | None, **extra: Any) -> dict[str, Any]:
    """Build a score row whose ``rank`` is its position in the response, as the backend sends it."""
    return {"ticker": ticker, "rank": position, "score": score, "score_history": history, **extra}


def test_overall_rank_comes_from_the_newest_history_point() -> None:
    """The place among all companies replaces the position in the response."""
    history = [{"date": "2026-12-27", "score": 1.184, "rank": 14730}, {"date": "2026-12-28", "score": 1.183, "rank": 14791}]
    resp = server._use_overall_rank({"data": [_ranked_row("T", 1, 1.183, history)]})

    assert resp["data"][0]["rank"] == 14791
    assert resp["data"][0]["score_history"] == history


def test_overall_rank_is_none_when_history_does_not_match_the_score() -> None:
    """A rank that belongs to another score is worse than no rank."""
    point = {"date": "2026-12-28", "score": 1.183, "rank": 14791}
    resp = server._use_overall_rank(
        {
            "data": [
                _ranked_row("SAVED_SYSTEM", 1, 0.42, [point]),
                _ranked_row("SOBA.DE", 2, 1.183, [point], duplicate_of="T"),
                _ranked_row("NO_HISTORY", 3, 1.1, None),
                _ranked_row("EMPTY_HISTORY", 4, 1.1, []),
                _ranked_row("NO_SCORE", 5, None, [{"date": "2026-12-28", "score": None, "rank": None}]),
            ]
        }
    )

    assert [row["rank"] for row in resp["data"]] == [None] * 5


def test_overall_rank_leaves_raw_and_error_payloads_untouched() -> None:
    """``full_rows=True`` keeps the backend's own numbering."""
    point = {"date": "2026-12-28", "score": 1.183, "rank": 14791}
    raw = {"data": [_ranked_row("T", 1, 1.183, [point])]}

    assert server._use_overall_rank(raw, full_rows=True)["data"][0]["rank"] == 1
    assert server._use_overall_rank({"error": "boom"}) == {"error": "boom"}
    assert server._use_overall_rank(None) is None


def test_ticker_lookups_return_the_overall_rank(monkeypatch: Any) -> None:
    """Both lookup tools apply it; ``scores_list`` keeps the position in the filtered list."""
    point = {"date": "2026-12-28", "score": 1.183, "rank": 14791}
    monkeypatch.setattr(server, "_guard", lambda fn, tool: {"data": [_ranked_row("T", 1, 1.183, [point])]})

    assert server.scores_show("T")["data"][0]["rank"] == 14791
    assert server.scores_for_tickers(["T"])["data"][0]["rank"] == 14791
    assert server.scores_show("T", full_rows=True)["data"][0]["rank"] == 1
    assert server.scores_list()["data"][0]["rank"] == 1
