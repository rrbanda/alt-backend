"""Asynchronous intelligence consumer for the alt-agi intelligence service.

Modes:
  disabled:      No intelligence retrieval or evaluation. Baseline order always submitted.
  shadow:        Retrieve and evaluate intelligence; log counterfactual; actual order = baseline.
  active_paper:  Intelligence-adjusted quantity submitted as actual order (Paper only).
                 Baseline quantity is preserved alongside for attribution and research.
                 Active Paper is Paper brokerage only. Live execution is never authorized.

In all modes, the execution path reads only the already-validated local cache.
No HTTP call or Hermes invocation occurs during breakout signal evaluation.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

CONSUMER_VERSION = "rank-aware-v1"
ACTIVE_PAPER_POLICY_ID = "rank-aware-allocation-research-v0"
ACTIVE_PAPER_POLICY_VERSION = "0.1.0-experimental"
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
    """Shadow-mode intelligence consumer. Never modifies actual trading decisions."""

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
                "Note: 'active' is not a valid mode — use 'active_paper' for Paper-only intelligence execution."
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
        """True when intelligence-adjusted quantities are submitted as actual orders (Paper only)."""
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

        cache_ttl = int(getattr(settings, "ALT_AGI_CACHE_MAX_SECONDS", 300) or 300)
        cache_key = f"ranking:{candidate_snapshot_id}"
        if cache_key in _cache:
            cached_at, cached_val = _cache[cache_key]
            if (_now_utc() - cached_at).total_seconds() < cache_ttl:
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
            if isinstance(typed_out, str):
                try:
                    typed_out = json.loads(typed_out)
                except Exception:
                    typed_out = {}
            if isinstance(typed_out, dict) and typed_out.get("candidate_snapshot_id") == candidate_snapshot_id:
                _cache[cache_key] = (_now_utc(), item)
                return item

        # Do not cache negative results indefinitely — only for a short interval
        # so we retry soon if intelligence becomes available
        _cache[cache_key] = (_now_utc(), None)
        return None

    def shadow_evaluate(
        self,
        baseline_decision: dict,
        candidate_snapshot_id: str,
        ranking_record: dict | None,
        session_date: str,
        config_digest: str,
        allocation_inputs: dict | None = None,
    ) -> dict:
        """Evaluate shadow decision using actual orb_portfolio allocation math.

        The actual baseline_decision is NEVER modified.
        The shadow decision uses the same allocation math but with a research
        multiplier applied to risk_pct based on contextual rank.

        research_policy: 'rank-aware-allocation-research-v0'
          - top 50% of candidates: full risk budget (multiplier 1.0)
          - bottom 50%: reduced risk budget (multiplier 0.5)
        This is an EXPERIMENTAL hypothesis, NOT a validated production policy.
        """
        # Reject non-operational records (expired, synthetic, incomplete)
        if not self.enabled or ranking_record is None or not _is_operational(ranking_record):
            return {
                "consumption_result": "FALLBACK",
                "reason_code": (
                    "INTELLIGENCE_UNAVAILABLE" if ranking_record is None
                    else "INTELLIGENCE_NOT_OPERATIONAL"
                ),
                "baseline_decision": baseline_decision,
                "shadow_decision": baseline_decision,
                "intelligence_id": None,
                "intelligence_ids_applied": [],
                "policy_id": ACTIVE_PAPER_POLICY_ID,
                "policy_version": ACTIVE_PAPER_POLICY_VERSION,
                "evaluated_at": _now_utc().isoformat(),
                "session_date": session_date,
                "note": "No applicable intelligence — baseline preserved unchanged",
            }

        typed_out = ranking_record.get("typed_output", {})
        if isinstance(typed_out, str):
            try:
                typed_out = json.loads(typed_out)
            except Exception:
                typed_out = {}

        rankings = typed_out.get("rankings", []) if isinstance(typed_out, dict) else []
        ranking_map = {r["symbol"]: r["contextual_rank"] for r in rankings}
        n = max(len(rankings), 1)

        shadow_allocations = {}
        for symbol, baseline_qty in baseline_decision.get("allocations", {}).items():
            cr = ranking_map.get(symbol)
            if cr is None:
                shadow_allocations[symbol] = {
                    "baseline_qty": baseline_qty,
                    "shadow_qty": baseline_qty,
                    "research_multiplier": 1.0,
                    "note": "RANK_UNKNOWN — baseline preserved",
                }
                continue

            midpoint = max(n // 2, 1)
            multiplier = Decimal("1.0") if cr <= midpoint else Decimal("0.5")

            # Compute genuine hypothetical quantity using orb_portfolio math
            shadow_qty = baseline_qty
            if allocation_inputs and baseline_qty > 0:
                try:
                    from app.research.orb_portfolio import allocate, COST_RESERVE_PER_SHARE
                    from decimal import Decimal as _D

                    inputs = allocation_inputs.get(symbol, {})
                    if inputs:
                        equity = _D(str(inputs["equity"]))
                        worst_entry = _D(str(inputs.get("worst_entry_price", inputs.get("entry_price", "0"))))
                        stop_price_v = _D(str(inputs["stop_price"]))
                        cash_free = _D(str(inputs.get("cash_free", str(equity))))
                        # Correct research allocation: pass risk_budget_multiplier to allocate().
                        # This scales ONLY q_trade (per-trade risk constraint):
                        #   q_trade_research = floor(eff_eq * RISK_PER_TRADE * multiplier / rshare)
                        # All other constraints (cash, liquidity, symbol, gross, portfolio)
                        # use actual values. multiplier=1.0 exactly reproduces baseline.
                        # Actual equity, capital ceiling and portfolio limits are UNCHANGED.
                        result = allocate(
                            equity=equity,           # actual equity — NEVER scaled
                            cash_free=cash_free,     # actual cash — NEVER scaled
                            open_risk_usd=_D(str(inputs.get("open_risk_usd", "0"))),
                            symbol_used_usd=_D(str(inputs.get("symbol_used_usd", "0"))),
                            gross_used_usd=_D(str(inputs.get("gross_used_usd", "0"))),
                            worst_entry_price=worst_entry,
                            stop_price=stop_price_v,
                            or_volume=int(inputs.get("or_volume", 100000)),
                            capital_ceiling=str(inputs.get("capital_ceiling", "ACCOUNT_EQUITY")),
                            risk_budget_multiplier=multiplier,  # only q_trade is affected
                        )
                        shadow_qty = result.quantity
                except Exception as exc:
                    logger.debug("Counterfactual allocation error (non-fatal): %s", exc)
                    shadow_qty = baseline_qty

            is_active = self.active_paper
            shadow_allocations[symbol] = {
                "baseline_qty": baseline_qty,
                "shadow_qty": int(shadow_qty),
                "research_multiplier": float(multiplier),
                "contextual_rank": cr,
                # In active_paper mode shadow_qty IS the actual order qty
                "note": (
                    f"ACTIVE_PAPER rank={cr}/{n} multiplier={float(multiplier):.1f}x — actual order = shadow_qty={int(shadow_qty)}"
                    if is_active else
                    f"SHADOW_ONLY rank={cr}/{n} multiplier={float(multiplier):.1f}x — actual order is baseline_qty={baseline_qty}"
                ),
            }

        consumption = "ACTIVE_PAPER" if self.active_paper else "SHADOW_ONLY"
        reason = "ACTIVE_PAPER_MODE" if self.active_paper else "SHADOW_MODE_ACTIVE"
        # In active_paper mode, record which intelligence IDs were actually applied
        intel_id = ranking_record.get("intelligence_id")
        applied_ids = [intel_id] if (intel_id and self.active_paper) else []

        return {
            "consumption_result": consumption,
            "reason_code": reason,
            "baseline_decision": baseline_decision,
            "shadow_decision": {
                "allocations": shadow_allocations,
                "note": (
                    "ACTIVE_PAPER — shadow_qty is the actual submitted quantity."
                    if self.active_paper else
                    "RESEARCH_ONLY — no actual order modified. shadow_qty is hypothetical only."
                ),
            },
            "intelligence_id": intel_id,
            "intelligence_ids_applied": applied_ids,
            "candidate_snapshot_id": candidate_snapshot_id,
            "ranking_completeness": typed_out.get("completeness") if isinstance(typed_out, dict) else None,
            "policy_id": ACTIVE_PAPER_POLICY_ID,
            "policy_version": ACTIVE_PAPER_POLICY_VERSION,
            "evaluated_at": _now_utc().isoformat(),
            "session_date": session_date,
        }


async def record_attribution(
    db_session,
    *,
    session_id: str,
    signal_id: str | None,
    account_id: str,
    symbol: str,
    shadow_result: dict,
    actual_quantity: int | None,
    candidate_snapshot_id: str | None = None,
    candidate_content_digest: str | None = None,
) -> bool:
    """Persist decision attribution to PostgreSQL. Never raises into caller."""
    import uuid
    from sqlalchemy import text

    try:
        attr_id = str(uuid.uuid4())
        intel_ids = []
        if shadow_result.get("intelligence_id"):
            intel_ids = [shadow_result["intelligence_id"]]

        shadow_allocs = shadow_result.get("shadow_decision", {})
        if shadow_allocs == shadow_result.get("baseline_decision"):
            shadow_qty = None
        else:
            sym_alloc = shadow_allocs.get("allocations", {}).get(symbol, {})
            shadow_qty = sym_alloc.get("shadow_qty") if isinstance(sym_alloc, dict) else None

        baseline_qty = shadow_result.get("baseline_decision", {}).get("allocations", {}).get(symbol)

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
                "intel_applied": [],
                "receipt_time": None,
                "policy_id": shadow_result.get("policy_id", "BASELINE"),
                "policy_version": shadow_result.get("policy_version", ""),
                "baseline_qty": baseline_qty,
                "shadow_qty": shadow_qty,
                "actual_qty": actual_quantity,
                "consumption_result": shadow_result.get("consumption_result", "FALLBACK"),
                "reason_code": shadow_result.get("reason_code"),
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
        logger.info("Intelligence consumer: disabled (ALT_AGI_API_URL not configured or mode=disabled)")
        return IntelligenceConsumer(
            base_url=base_url or "http://localhost:8090",
            api_token=api_token,
            mode="disabled",
            installation_id=installation_id,
        )

    if mode == "active_paper":
        logger.info(
            "Intelligence consumer: ACTIVE_PAPER mode enabled url=%s policy=%s/%s",
            base_url, ACTIVE_PAPER_POLICY_ID, ACTIVE_PAPER_POLICY_VERSION,
        )
    else:
        logger.info("Intelligence consumer: mode=%s url=%s", mode, base_url)

    return IntelligenceConsumer(
        base_url=base_url,
        api_token=api_token,
        mode=mode,
        installation_id=installation_id,
    )
