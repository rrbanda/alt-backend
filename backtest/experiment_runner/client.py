"""alt-agi HTTP client and its error classification."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from urllib.parse import quote

import httpx

from backtest.experiment_runner.common import logger


class AltAgiHTTPError(RuntimeError):
    """alt-agi answered with an HTTP error status (it is reachable)."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status

    @property
    def definitive(self) -> bool:
        """A 4xx other than 408/429: alt-agi rejected the request itself. 5xx, 408 and
        429 are transient — retry later, never drop the result."""
        return 400 <= self.status < 500 and self.status not in (408, 429)


def is_transient(exc: BaseException) -> bool:
    """Network error, timeout, 5xx, 408 or 429 → keep the result pending and re-post."""
    if isinstance(exc, httpx.TransportError):
        return True
    return isinstance(exc, AltAgiHTTPError) and not exc.definitive


def _p(experiment_id: str) -> str:
    """URL path segment for an experiment id (ids are never trusted raw)."""
    return quote(str(experiment_id), safe="")


# ---------------------------------------------------------------------------
# alt-agi client
# ---------------------------------------------------------------------------


PROOF_CARD_MARKER = "alt-agi-proof-card:"


class AltAgiClient:
    """Thin HTTP client. The token is held only in the Authorization header and is
    never logged or included in error messages."""

    def __init__(self, base_url: str, token: str, *, timeout: float = 30.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        if not token:
            raise ValueError("missing alt-agi token")
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"), timeout=timeout, transport=transport,
            headers={"Authorization": f"Bearer {token}"},
        )

    def close(self) -> None:
        self._http.close()

    def _req(self, method: str, path: str, body: Any = None) -> httpx.Response:
        resp = self._http.request(method, path, json=body)
        if resp.status_code >= 400:
            raise AltAgiHTTPError(
                f"alt-agi {method} {path} → HTTP {resp.status_code}: {resp.text[:500]}",
                resp.status_code)
        return resp

    def put_catalog(self, catalog: dict[str, Any]) -> None:
        self._req("PUT", "/v1/experiments/catalog", catalog)

    def claim(self, phases: Sequence[str] | None = None) -> dict[str, Any] | None:
        """POST /claim with ``{"phases": [...]}`` (contract v1.7) — alt-agi hands out only
        claims of a listed phase. An alt-agi that does not know "forward" answers 422; the
        claim is then retried without it (a forward-only request claims nothing)."""
        body: dict[str, Any] = {"phases": list(phases)} if phases else {}
        try:
            resp = self._req("POST", "/v1/experiments/claim", body)
        except AltAgiHTTPError as exc:
            if exc.status != 422 or not phases or "forward" not in phases:
                raise
            rest = [p for p in phases if p != "forward"]
            logger.warning("alt-agi refused the forward phase (HTTP 422); %s", 
                           f"retrying with {rest}" if rest else "no forward claims")
            if not rest:
                return None
            resp = self._req("POST", "/v1/experiments/claim", {"phases": rest})
        if resp.status_code == 204 or not resp.content:
            return None
        data: dict[str, Any] = resp.json()
        return data

    def post_result(self, experiment_id: str, body: dict[str, Any]) -> None:
        self._req("POST", f"/v1/experiments/{_p(experiment_id)}/runner-result", body)

    def post_failure(self, experiment_id: str, claim_id: str, error: str) -> None:
        self._req("POST", f"/v1/experiments/{_p(experiment_id)}/runner-failure",
                  {"claim_id": claim_id, "error": error[:2000]})

    def get_promotions(self) -> list[dict[str, Any]]:
        data = self._req("GET", "/v1/experiments/promotions").json()
        items: list[dict[str, Any]] = data.get("items", []) if isinstance(data, dict) else []
        return items

    def post_promotion_pr(self, experiment_id: str, pr_url: str) -> None:
        self._req("POST", f"/v1/experiments/{_p(experiment_id)}/promotion-pr",
                  {"pr_url": pr_url})

    def post_promotion_status(self, experiment_id: str, pr_url: str, state: str) -> None:
        self._req("POST", f"/v1/experiments/{_p(experiment_id)}/promotion-status",
                  {"pr_url": pr_url, "state": state})

    def post_alert(self, event: str, text: str, severity: str = "warning",
                   **fields: str) -> None:
        """POST /v1/ops/alerts/worker (alt-agi ops alerts; the promoter principal must be in
        ALT_AGI_WORKER_ALERT_PRINCIPALS). Raises on HTTP errors — callers treat it as
        best effort."""
        self._req("POST", "/v1/ops/alerts/worker",
                  {"text": text[:1000], "event": event, "severity": severity,
                   "environment": "paper", **{k: str(v)[:200] for k, v in fields.items()}})

    def post_skip_replays(self, session_date: str, items: list[dict[str, Any]], *,
                          engine_ref: str | None = None, engine_digest: str | None = None) -> None:
        """POST /v1/analytics/levers/skip-replays (runner principal only): the drift
        monitor's counterfactual replays of breakouts alt-agi's skip levers vetoed."""
        self._req("POST", "/v1/analytics/levers/skip-replays",
                  {"session_date": session_date, "items": items,
                   "engine_ref": (engine_ref or None) and str(engine_ref)[:64],
                   "engine_digest": (engine_digest or None) and str(engine_digest)[:64]})

    def get_levers(self, environment: str = "paper") -> dict[str, Any]:
        """alt-agi's AI lever registry (GET /v1/analytics/levers) — per-lever value verdicts."""
        data = self._req("GET", f"/v1/analytics/levers?environment={_p(environment)}").json()
        if not isinstance(data, dict) or not isinstance(data.get("levers"), list):
            raise AltAgiHTTPError("alt-agi lever registry response has no levers list", 502)
        return data

    def get_proof_markdown(self, experiment_id: str) -> str:
        """alt-agi's proof card rendered for a PR body (GET /proof?format=markdown).

        Server-rendered from stored, server-computed fields only; the agent's hypothesis
        appears in it only when the proposing run read no non-public evidence."""
        text = self._req("GET", f"/v1/experiments/{_p(experiment_id)}/proof?format=markdown").text
        if PROOF_CARD_MARKER not in text:
            raise AltAgiHTTPError("alt-agi proof card markdown has no proof-card marker", 502)
        return text

    # contract v1.7: forward-confirmation reversals
    def get_reversals(self) -> list[dict[str, Any]]:
        data = self._req("GET", "/v1/experiments/reversals").json()
        items: list[dict[str, Any]] = data.get("items", []) if isinstance(data, dict) else []
        return items

    def post_reversal_pr(self, experiment_id: str, pr_url: str) -> None:
        self._req("POST", f"/v1/experiments/{_p(experiment_id)}/reversal-pr",
                  {"pr_url": pr_url})

    def post_reversal_status(self, experiment_id: str, pr_url: str, state: str) -> None:
        self._req("POST", f"/v1/experiments/{_p(experiment_id)}/reversal-status",
                  {"pr_url": pr_url, "state": state})
