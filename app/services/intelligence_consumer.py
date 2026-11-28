"""Asynchronous intelligence consumer for the alt-agi intelligence service.

Operates in SHADOW mode only: evaluates how intelligence would affect strategy
decisions without changing actual order quantity, trade eligibility, stop
placement, entry timing or portfolio risk.

The strategy's authoritative execution path is NEVER modified by this module.
Shadow evaluation is logged for attribution and research purposes only.

Modes:
  disabled: No intelligence retrieval or evaluation.
  shadow:   Retrieve and evaluate intelligence; log counterfactual; never apply.
  (active mode is NOT implemented in this stage.)
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

CONSUMER_VERSION = "shadow-v1"
POLICY_ID = "rank-aware-allocation-research-v0"

_cache: dict[str, tuple[datetime, Any]] = {}
_CACHE_TTL_SECONDS = 300


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _is_operational(record: dict) -> bool:
    """True if the intelligence record is applicable for shadow evaluation."""
    if record.get("status") != "COMPLETE":
        return False
    ctx = record.get("context", {})
    if ctx.get("source_type") == "SYNTHETIC_FIXTURE":
        return False
    # Expiry check
    valid_until = record.get("valid_until")
    if valid_until:
        try:
            vu = datetime.fromisoformat(str(valid_until).replace("Z", "+00:00"))
            if vu < _now_utc():
                return False
        except (ValueError, TypeError):
            return False
    return True


class IntelligenceConsumer:
    """Shadow-mode intelligence consumer. Never modifies actual trading decisions."""

    def __init__(
        self,
        base_url: str,
        api_token: str,
        strategy_id: str = "ALT-ORB-01",
        installation_id: str = "",
        mode: str = "shadow",
    ) -> None:
        if mode not in ("disabled", "shadow"):
            raise ValueError(f"Unsupported mode: {mode!r}. Only 'disabled' and 'shadow' are allowed.")
        self._base = base_url.rstrip("/")
        self._token = api_token
        self._strategy_id = strategy_id
        self._installation_id = installation_id
        self._mode = mode

    @property
    def enabled(self) -> bool:
        return self._mode != "disabled"

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self._token:
            h["Authorization"] = f"Bearer {self._token}"
        return h

    async def _get(self, path: str, params: dict | None = None) -> Any:
        url = f"{self._base}{path}"
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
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
        Results are cached for CACHE_TTL_SECONDS to avoid repeated calls.
        """
        if not self.enabled:
            return None

        cache_key = f"ranking:{candidate_snapshot_id}"
        if cache_key in _cache:
            cached_at, cached_val = _cache[cache_key]
            if (_now_utc() - cached_at).total_seconds() < _CACHE_TTL_SECONDS:
                return cached_val

        try:
            result = await self._get("/v1/intelligence", {
                "typed_output_type": "CandidateRanking",
                "strategy_id": strategy_id or self._strategy_id,
                "session_date": session_date,
                "exclude_expired": "true",
                "exclude_fixtures": "true",
                "limit": 20,
            })
        except (httpx.HTTPError, Exception) as exc:
            logger.debug("Intelligence unavailable: %s", exc)
            return None

        for item in result.get("items", []):
            if not _is_operational(item):
                continue
            typed_out = item.get("typed_output", {})
            if isinstance(typed_out, dict) and typed_out.get("candidate_snapshot_id") == candidate_snapshot_id:
                _cache[cache_key] = (_now_utc(), item)
                return item

        _cache[cache_key] = (_now_utc(), None)
        return None

    def shadow_evaluate(
        self,
        baseline_decision: dict,
        candidate_snapshot_id: str,
        ranking_record: dict | None,
        session_date: str,
        config_digest: str,
    ) -> dict:
        """Evaluate what an intelligence-aware decision WOULD be (shadow only).

        Returns attribution dict. Never modifies baseline_decision.
        The actual trading decision remains the baseline_decision regardless.
        """
        if not self.enabled or ranking_record is None:
            return {
                "consumption_result": "FALLBACK",
                "reason_code": "INTELLIGENCE_UNAVAILABLE",
                "baseline_decision": baseline_decision,
                "shadow_decision": baseline_decision,
                "intelligence_id": None,
                "policy_id": POLICY_ID,
                "policy_version": CONSUMER_VERSION,
                "evaluated_at": _now_utc().isoformat(),
                "session_date": session_date,
                "note": "No applicable intelligence — baseline preserved unchanged",
            }

        typed_out = ranking_record.get("typed_output", {})
        rankings = typed_out.get("rankings", []) if isinstance(typed_out, dict) else []
        ranking_map = {r["symbol"]: r["contextual_rank"] for r in rankings}
        n = len(rankings)

        # Compute what the shadow decision would look like (counterfactual only)
        shadow_allocations = {}
        for symbol, baseline_qty in baseline_decision.get("allocations", {}).items():
            cr = ranking_map.get(symbol)
            if cr is None:
                shadow_allocations[symbol] = {
                    "baseline_qty": baseline_qty,
                    "shadow_qty": baseline_qty,  # unchanged — no rank info
                    "note": "RANK_UNKNOWN",
                }
            else:
                midpoint = max(n // 2, 1)
                # Research hypothesis: lower half gets reduced research budget
                # This is SHADOW ONLY — not applied to actual orders
                multiplier = 1.0 if cr <= midpoint else 0.5
                shadow_allocations[symbol] = {
                    "baseline_qty": baseline_qty,
                    "shadow_qty": baseline_qty,  # ACTUAL qty UNCHANGED
                    "research_multiplier": multiplier,
                    "contextual_rank": cr,
                    "note": f"SHADOW_ONLY — actual order unchanged",
                }

        return {
            "consumption_result": "SHADOW_ONLY",
            "reason_code": "SHADOW_MODE_ACTIVE",
            "baseline_decision": baseline_decision,
            "shadow_decision": {
                "allocations": shadow_allocations,
                "note": "RESEARCH_ONLY — no actual order modification",
            },
            "intelligence_id": ranking_record.get("intelligence_id"),
            "candidate_snapshot_id": candidate_snapshot_id,
            "ranking_completeness": typed_out.get("completeness") if isinstance(typed_out, dict) else None,
            "policy_id": POLICY_ID,
            "policy_version": CONSUMER_VERSION,
            "evaluated_at": _now_utc().isoformat(),
            "session_date": session_date,
        }


def build_consumer_from_settings() -> IntelligenceConsumer:
    """Construct an IntelligenceConsumer from application settings.

    Returns a disabled consumer if ALT_AGI settings are not configured.
    """
    base_url = getattr(settings, "ALT_AGI_API_URL", "") or ""
    api_token = getattr(settings, "ALT_AGI_API_TOKEN", "") or ""
    mode = getattr(settings, "ALT_AGI_CONSUMER_MODE", "disabled") or "disabled"
    installation_id = getattr(settings, "INSTALLATION_ID", "") or ""

    if not base_url or mode == "disabled":
        logger.info("Intelligence consumer: disabled (ALT_AGI_API_URL not configured or mode=disabled)")
        return IntelligenceConsumer(
            base_url=base_url or "http://localhost:8090",
            api_token=api_token,
            mode="disabled",
            installation_id=installation_id,
        )

    logger.info("Intelligence consumer: mode=%s url=%s", mode, base_url)
    return IntelligenceConsumer(
        base_url=base_url,
        api_token=api_token,
        mode=mode,
        installation_id=installation_id,
    )
