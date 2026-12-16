"""Asynchronous intelligence consumer for the alt-agi intelligence service.

Modes:
  disabled:      No intelligence retrieval. All candidates proceed (tier='unranked').
  shadow:        Fetch and classify candidates into tiers; log which tier each signal
                 comes from for research. Actual execution is unchanged — all candidates
                 that pass the ORB mechanical filter proceed regardless of tier.
  active_paper:  Intelligence gate is active. Candidates classified as 'doubtful' are
                 excluded from breakout watching before the entry window opens.
                 'approved' and 'unranked' candidates proceed normally.
                 Active Paper is Paper brokerage only. Live execution is never authorized.

Architecture:
  Intelligence operates at CANDIDATE SELECTION (before 09:35 freeze), not at
  position sizing. The gate answers "should this symbol be on today's watchlist?"
  not "how much should we trade it?". For approved candidates, ALT-ORB-01 runs
  fully deterministically — full baseline size, unchanged mechanics.

  Fail-open: if intelligence is unavailable at freeze time, all candidates proceed
  with tier='unranked'. No trade is missed due to intelligence unavailability.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

CONSUMER_VERSION = "candidate-gate-v1"
POLICY_ID = "candidate-gate-research-v1"
POLICY_VERSION = "1.0.0"

_cache: dict[str, tuple[datetime, Any]] = {}
_CACHE_TTL_SECONDS = 300


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _is_operational(record: dict) -> bool:
    """True if the intelligence record is applicable for candidate classification."""
    if record.get("status") != "COMPLETE":
        return False
    ctx = record.get("context", {})
    if ctx.get("source_type") in ("SYNTHETIC_FIXTURE", "QUARANTINED_FIXTURE"):
        return False
    # Expiry check — missing expiry is NOT treated as valid
    valid_until = record.get("valid_until")
    if not valid_until:
        return False
    try:
        vu = datetime.fromisoformat(str(valid_until).replace("Z", "+00:00"))
        if vu < _now_utc():
            return False
    except (ValueError, TypeError):
        return False
    return True


class IntelligenceConsumer:
    """Intelligence consumer that gates candidates at freeze time.

    The intelligence signal answers "is this symbol worth watching today?"
    not "how much should we trade?". For candidates that pass the gate,
    ALT-ORB-01 runs fully deterministically with unchanged position sizing.
    """

    _ALLOWED_MODES = ("disabled", "shadow", "active_paper")

    def __init__(
        self,
        base_url: str,
        api_token: str,
        strategy_id: str = "ALT-ORB-01",
        installation_id: str = "",
        mode: str = "disabled",
    ) -> None:
        if mode not in self._ALLOWED_MODES:
            raise ValueError(
                f"Unsupported mode: {mode!r}. Allowed: {self._ALLOWED_MODES}. "
                "Note: 'active' is not a valid mode — use 'active_paper' for Paper-only gate."
            )
        self._base = base_url.rstrip("/")
        self._token = api_token
        self._strategy_id = strategy_id
        self._installation_id = installation_id
        self._mode = mode

    @property
    def enabled(self) -> bool:
        return self._mode != "disabled"

    @property
    def active_paper(self) -> bool:
        """True when intelligence gate is active (doubtful candidates excluded)."""
        return self._mode == "active_paper"

    @property
    def gate_active(self) -> bool:
        """Alias for active_paper — True when doubtful candidates are excluded."""
        return self._mode == "active_paper"

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self._token:
            h["Authorization"] = f"Bearer {self._token}"
        return h

    async def _get(self, path: str, params: dict | None = None) -> Any:
        url = f"{self._base}{path}"
        timeout = float(getattr(settings, "ALT_AGI_REQUEST_TIMEOUT_SECONDS", 5.0) or 5.0)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            resp = await client.get(url, headers=self._headers(), params=params or {})
            resp.raise_for_status()
            return resp.json()

    async def fetch_candidate_ranking(
        self,
        candidate_snapshot_id: str,
        strategy_id: str | None = None,
        session_date: str | None = None,
    ) -> dict | None:
        """Retrieve applicable CandidateRanking for the given snapshot.

        Returns the ranking record dict or None if unavailable or expired.
        """
        if not self.enabled:
            return None

        full_ttl = int(getattr(settings, "ALT_AGI_CACHE_MAX_SECONDS", 300) or 300)
        cache_key = f"ranking:{candidate_snapshot_id}"
        if cache_key in _cache:
            cached_at, cached_val = _cache[cache_key]
            # If the cached record is from the deterministic pipeline, use a short TTL (90s)
            # so Hermes can supersede it with a richer record within the first few minutes.
            # Once a non-deterministic (Hermes) record is cached, use the full TTL —
            # the gate decision is locked for the session.
            # model_id is a top-level field on the intelligence record, not inside typed_output
            cached_model = cached_val.get("model_id", "") if cached_val else ""
            is_deterministic = cached_model == "deterministic" or not cached_model
            effective_ttl = 90 if is_deterministic else full_ttl
            if (_now_utc() - cached_at).total_seconds() < effective_ttl:
                return cached_val

        try:
            result = await self._get(
                "/v1/intelligence",
                {
                    "typed_output_type": "CandidateRanking",
                    "strategy_id": strategy_id or self._strategy_id,
                    "environment": str(getattr(settings, "ENVIRONMENT", "paper")),
                    "exclude_expired": "true",
                    "exclude_fixtures": "true",
                    "exclude_superseded": "true",
                    "limit": 5,
                },
            )
        except (httpx.HTTPError, Exception) as exc:
            logger.debug("Intelligence unavailable: %s", exc)
            return None

        # Collect all operational matching records; prefer non-deterministic (Hermes) over deterministic.  # noqa: E501
        # alt-agi may have both: deterministic (fast, floor) and Hermes (slower, richer).
        # Hermes records supersede the floor — we want the richest available record.
        deterministic_fallback = None
        for item in result.get("items", []):
            if not _is_operational(item):
                continue
            typed_out = item.get("typed_output", {})
            if isinstance(typed_out, str):
                try:
                    typed_out = json.loads(typed_out)
                except Exception:
                    typed_out = {}
            if not isinstance(typed_out, dict):
                continue
            if typed_out.get("candidate_snapshot_id") != candidate_snapshot_id:
                continue
            # model_id is a top-level field on the intelligence record, not inside typed_output
            model_id = item.get("model_id", "")
            if model_id == "deterministic" or not model_id:
                # Keep as fallback; continue scanning for a Hermes record
                if deterministic_fallback is None:
                    deterministic_fallback = item
            else:
                # Non-deterministic (Hermes or other LLM) — prefer this
                _cache[cache_key] = (_now_utc(), item)
                return item

        # No Hermes record found — use deterministic floor if available
        if deterministic_fallback is not None:
            _cache[cache_key] = (_now_utc(), deterministic_fallback)
            return deterministic_fallback

        _cache[cache_key] = (_now_utc(), None)
        return None

    def get_candidate_tiers(
        self,
        candidates: list[dict],
        ranking_record: dict | None,
        threshold: float = 0.5,
    ) -> dict[str, str]:
        """Classify each candidate as 'approved', 'doubtful', or 'unranked'.

        'approved'  — intelligence places this symbol in the top (threshold) fraction
                      by contextual_rank. Full ALT-ORB-01 mechanics apply.
        'doubtful'  — intelligence places this symbol in the bottom fraction.
                      In active_paper mode, excluded from breakout watching.
                      In shadow mode, watched but tier is recorded for research.
        'unranked'  — intelligence has no opinion on this symbol (not in its ranking).
                      Treated as approved — no signal is blocked.

        If ranking_record is None or not operational, all candidates return 'unranked'
        and all proceed normally (fail-open).

        threshold: fraction of ranked candidates to classify as 'approved'.
                   0.5 = top half approved, bottom half doubtful.
                   0.0 = all pass (effectively disabled even in active_paper mode).
                   1.0 = all pass (all approved).
        """
        tiers = {c["symbol"]: "unranked" for c in candidates}

        if not self.enabled:
            return tiers  # disabled mode → all unranked regardless of ranking content

        if not ranking_record or not _is_operational(ranking_record):
            return tiers

        typed = ranking_record.get("typed_output", {})
        if isinstance(typed, str):
            try:
                typed = json.loads(typed)
            except Exception:
                return tiers
        rankings = typed.get("rankings", []) if isinstance(typed, dict) else []
        if not rankings:
            return tiers

        n = len(rankings)
        cutoff = max(1, int(n * threshold))  # at least 1 symbol approved

        for rec in rankings:
            sym = rec.get("symbol")
            rank = rec.get("contextual_rank")
            if sym and isinstance(rank, int) and sym in tiers:
                tiers[sym] = "approved" if rank <= cutoff else "doubtful"

        return tiers

    def get_ranking_details(
        self,
        ranking_record: dict | None,
    ) -> dict[str, dict]:
        """Extract per-symbol predicted_return_pct and risk_estimate_pct from rankings.

        Returns {symbol: {"predicted_return_pct": float|None, "risk_estimate_pct": float|None,
                          "reasoning": str|None}}.
        Empty dict if ranking_record is unavailable.
        """
        if not ranking_record:
            return {}
        typed = ranking_record.get("typed_output", {})
        if isinstance(typed, str):
            try:
                typed = json.loads(typed)
            except Exception:
                return {}
        rankings = typed.get("rankings", []) if isinstance(typed, dict) else []
        details: dict[str, dict] = {}
        for rec in rankings:
            sym = rec.get("symbol")
            if sym:
                details[sym] = {
                    "predicted_return_pct": rec.get("predicted_return_pct"),
                    "risk_estimate_pct": rec.get("risk_estimate_pct"),
                    "reasoning": rec.get("reasoning"),
                }
        return details

    @staticmethod
    def get_model_tier(ranking_record: dict | None) -> str:
        """Return 'agent' if Hermes/LLM ran, 'deterministic' otherwise."""
        if not ranking_record:
            return "deterministic"
        model_id = ranking_record.get("model_id", "deterministic") or "deterministic"
        return "deterministic" if model_id == "deterministic" else "agent"

    async def fetch_market_regime(
        self,
        strategy_id: str | None = None,
    ) -> dict | None:
        """Fetch MarketRegimeAssessment from alt-agi.

        Returns the typed_output dict with direction, tail_scenarios, etc.
        or None if unavailable. Fail-open.
        """
        if not self.enabled:
            return None
        try:
            result = await self._get(
                "/v1/intelligence",
                {
                    "typed_output_type": "MarketRegimeAssessment",
                    "strategy_id": strategy_id or self._strategy_id,
                    "environment": str(getattr(settings, "ENVIRONMENT", "paper")),
                    "exclude_expired": "true",
                    "exclude_fixtures": "true",
                    "limit": 1,
                },
            )
            items = result.get("items", [])
            if not items:
                return None
            item = items[0]
            if not _is_operational(item):
                return None
            typed = item.get("typed_output", {})
            if isinstance(typed, str):
                try:
                    typed = json.loads(typed)
                except Exception:
                    return None
            return typed if isinstance(typed, dict) else None
        except Exception as exc:
            logger.debug("market_regime fetch failed: %s", exc)
            return None


async def record_attribution(
    db_session,
    *,
    session_id: str,
    signal_id: str | None,
    account_id: str,
    symbol: str,
    intelligence_tier: str,
    consumption_result: str,
    baseline_quantity: int | None,
    actual_quantity: int | None,
    candidate_snapshot_id: str | None = None,
    candidate_content_digest: str | None = None,
    intelligence_id: str | None = None,
    reason_code: str | None = None,
) -> bool:
    """Persist decision attribution to PostgreSQL. Never raises into caller."""
    import uuid

    from sqlalchemy import text

    try:
        attr_id = str(uuid.uuid4())
        intel_ids = [intelligence_id] if intelligence_id else []

        await db_session.execute(
            text("""
                INSERT INTO orb_decision_attribution (
                    id, session_id, signal_id, account_id, symbol,
                    candidate_snapshot_id, candidate_content_digest,
                    intelligence_ids_considered, intelligence_ids_applied,
                    intelligence_receipt_time, decision_timestamp,
                    policy_id, policy_version,
                    baseline_quantity, shadow_quantity, actual_quantity,
                    consumption_result, reason_code
                ) VALUES (
                    :id, :session_id, :signal_id, :account_id, :symbol,
                    :cand_snap_id, :cand_digest,
                    :intel_considered, :intel_applied,
                    :receipt_time, now(),
                    :policy_id, :policy_version,
                    :baseline_qty, :shadow_qty, :actual_qty,
                    :consumption_result, :reason_code
                )
            """),
            {
                "id": attr_id,
                "session_id": session_id,
                "signal_id": signal_id,
                "account_id": account_id,
                "symbol": symbol,
                "cand_snap_id": candidate_snapshot_id,
                "cand_digest": candidate_content_digest,
                "intel_considered": intel_ids,
                "intel_applied": intel_ids if consumption_result == "GATE_APPROVED" else [],
                "receipt_time": None,
                "policy_id": POLICY_ID,
                "policy_version": POLICY_VERSION,
                "baseline_qty": baseline_quantity,
                "shadow_qty": None,  # no longer computed — gate is binary, not graded
                "actual_qty": actual_quantity,
                "consumption_result": consumption_result,
                "reason_code": reason_code or intelligence_tier,
            },
        )
        return True
    except Exception as exc:
        logger.warning("Attribution recording failed (non-fatal): %s", exc)
        return False


def build_consumer_from_settings() -> IntelligenceConsumer:
    """Construct an IntelligenceConsumer from application settings."""
    base_url = getattr(settings, "ALT_AGI_API_URL", "") or ""
    api_token = getattr(settings, "ALT_AGI_API_TOKEN", "") or ""
    mode = getattr(settings, "ALT_AGI_CONSUMER_MODE", "disabled") or "disabled"
    installation_id = getattr(settings, "INSTALLATION_ID", "") or ""

    if mode not in IntelligenceConsumer._ALLOWED_MODES:
        logger.warning("Invalid ALT_AGI_CONSUMER_MODE=%r — defaulting to disabled", mode)
        mode = "disabled"

    if not base_url or mode == "disabled":
        logger.info(
            "Intelligence consumer: disabled (ALT_AGI_API_URL not configured or mode=disabled)"
        )
        return IntelligenceConsumer(
            base_url=base_url or "http://localhost:8090",
            api_token=api_token,
            mode="disabled",
            installation_id=installation_id,
        )

    threshold = float(getattr(settings, "ALT_AGI_GATE_THRESHOLD", 0.5) or 0.5)
    logger.info(
        "Intelligence consumer: mode=%s url=%s gate_threshold=%.2f policy=%s/%s",
        mode,
        base_url,
        threshold,
        POLICY_ID,
        POLICY_VERSION,
    )

    return IntelligenceConsumer(
        base_url=base_url,
        api_token=api_token,
        mode=mode,
        installation_id=installation_id,
    )
