"""Retired writers stay absent from the API; product reads stay present."""

import re

from app.main import create_app


def test_legacy_writers_absent_and_product_reads_present():
    paths = create_app().openapi()["paths"]
    assert all(
        not any(
            word in path
            for word in (
                "STRAT-003-ORB",
                "strategy-runs",
                "paper-orders",
                "/internal/hermes",
                "claim-manual",
            )
        )
        for path in paths
    )
    # ALT-MOM-01 surfaces were removed on 2026-12-17.
    assert not any(
        path.startswith(("/api/v1/trading/", "/api/v1/tickets", "/api/v1/controls/standing-paper",
                         "/api/v1/controls/trading", "/api/v1/paper-service"))
        for path in paths
    )

    def norm(p):
        # FastAPI and the candidate contract use different path parameter names.
        return re.sub(r"\{[^}]+\}", "{}", p)

    # The unused desk API (accounts, orders, household, risk, ops, ...) was removed on 2026-12-18.
    assert not any(
        path.startswith(tuple("/api/v1/" + p for p in (
            "accounts", "orders", "positions", "household", "employer-plans", "plan-",
            "risk", "controls", "strategies", "backtests", "research", "alerts", "briefings",
            "notification-preferences", "threads", "audit", "home", "activity", "session",
            "capabilities", "events", "diagnostics", "reconciliations", "settlements",
        )))
        for path in paths
    )

    for path in (
        "/api/v1/health",
        "/api/v1/market/watchlists",
        "/api/v1/market/watchlists/sync",
        "/api/v1/market/watchlists/{watchlist_id}",
        "/api/v1/market/instruments/{instrument_id}",
        "/api/v1/market/instruments/{instrument_id}/bars/latest",
        "/api/v1/market/corporate-actions",
        "/api/v1/live/account",
        "/api/v1/live/positions",
        "/api/v1/intelligence-export/sessions",
    ):
        assert norm(path) in {norm(x) for x in paths}
