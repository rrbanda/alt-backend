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

    for path in (
        "/api/v1/household",
        "/api/v1/accounts",
        "/api/v1/employer-plans/{account_id}/menu",
    ):
        assert norm(path) in {norm(x) for x in paths}
