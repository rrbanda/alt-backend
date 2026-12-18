"""Asynchronous intelligence consumer for the alt-agi intelligence service.

Modes:
  disabled:      No intelligence retrieval. All candidates proceed (tier='unranked').
  shadow:        Fetch and classify candidates into tiers; log which tier each signal
                 comes from for research. Actual execution is unchanged — all candidates
                 that pass the ORB mechanical filter proceed regardless of tier.
  active_paper:  Intelligence gate is active. Candidates classified as 'doubtful' are
                 sized at 50% of baseline (they are still watched and may trade).
                 'approved' and 'unranked' candidates get the full baseline size.
                 Intelligence may only REDUCE size relative to the baseline risk
                 budget — see orb_entry.compute_entry_size().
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
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx

from app.config import settings

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

CONSUMER_VERSION = "candidate-gate-v1"
POLICY_ID = "candidate-gate-research-v1"
POLICY_VERSION = "1.0.0"

DEFAULT_GATE_THRESHOLD = 0.5


def resolve_gate_threshold(raw: object) -> float:
    """Parse ALT_AGI_GATE_THRESHOLD without swallowing a legitimate 0.0.

    ``float(x or 0.5)`` turned an explicit 0.0 ("gate disabled") into 0.5.
    Only a missing/blank/unparseable value falls back to the default.
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_GATE_THRESHOLD
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        logger.warning("Invalid ALT_AGI_GATE_THRESHOLD=%r — using %.2f", raw, DEFAULT_GATE_THRESHOLD)
        return DEFAULT_GATE_THRESHOLD
    if value != value:  # NaN
        return DEFAULT_GATE_THRESHOLD
    return value

_cache: dict[str, tuple[datetime, dict[str, Any] | None]] = {}
_CACHE_TTL_SECONDS = 300


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _is_operational(record: dict[str, Any]) -> bool:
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


def _not_expired(record: dict[str, Any]) -> bool:
    """True if valid_until is present, parseable and in the future."""
    valid_until = record.get("valid_until")
    if not valid_until:
        return False
    try:
        return datetime.fromisoformat(str(valid_until).replace("Z", "+00:00")) >= _now_utc()
    except (ValueError, TypeError):  # unparseable or naive timestamp
        return False

def regime_size_factors(regime: dict[str, Any] | None) -> tuple[float, float] | None:
    """Map a MarketRegimeAssessment typed_output to (direction_factor, tail_factor).

    direction_factor: BEARISH → 0.5, NEUTRAL → 0.75, anything else → 1.0.
        alt-agi's direction is largely SPY vs SMA50/SMA200, i.e. the same trend
        signal as the worker's local spy_below_sma200 check.
    tail_factor: 0.5 when an ``elevated_tail_risk`` scenario has prob_estimate
        > 0.07 (alt-agi emits this only for VIX > ~32), else 1.0. This is the
        same implied-volatility stress family as the worker's local vix_stress.

    Both factors are always in (0, 1]; intelligence can never upsize.
    Returns None when ``regime`` is not a dict (caller keeps prior factors).
    """
    if not isinstance(regime, dict):
        return None
    direction = regime.get("direction", "UNKNOWN")
    if direction == "BEARISH":
        direction_factor = 0.5
    elif direction == "NEUTRAL":
        direction_factor = 0.75
    else:
        direction_factor = 1.0
    tail_factor = 1.0
    for scen in regime.get("tail_scenarios") or []:
        if not isinstance(scen, dict):
            continue
        try:
            prob = float(scen.get("prob_estimate") or 0)
        except (TypeError, ValueError):
            continue
        if prob > 0.07 and "elevated_tail_risk" in str(scen.get("scenario", "")):
            tail_factor = 0.5
            break
    return direction_factor, tail_factor


# ── Eligibility (alt-agi EligibilityAssessment) ──────────────────────────────
# Reason codes come from alt-agi alt_agi/pipeline/event_risk.py build_eligibility();
# BLOCKING_REASONS there = {HALTED, SPLIT_WITHIN_2_SESSIONS, PRICE_BELOW_MIN, ILLIQUID}.
DEFAULT_ELIGIBILITY_HARD_REASONS: frozenset[str] = frozenset(
    {"HALTED", "SPLIT_WITHIN_2_SESSIONS", "ILLIQUID"}
)
_ELIGIBILITY_ACCEPTED_STATUSES = ("COMPLETE", "INSUFFICIENT_DATA")  # latter: halts feed down


# alt-agi pipeline/event_risk.py BLOCKING_REASONS — the only codes that can block.
KNOWN_ELIGIBILITY_BLOCKING_REASONS: frozenset[str] = frozenset(
    {"HALTED", "SPLIT_WITHIN_2_SESSIONS", "PRICE_BELOW_MIN", "ILLIQUID"}
)


def parse_hard_reasons(raw: object) -> frozenset[str]:
    """Comma-separated reason codes → frozenset (upper-cased). Blank/invalid → default."""
    if isinstance(raw, (list, tuple, set, frozenset)):
        items = [str(x) for x in raw]
    elif isinstance(raw, str):
        items = raw.split(",")
    else:
        return DEFAULT_ELIGIBILITY_HARD_REASONS
    codes = frozenset(x.strip().upper() for x in items if x and x.strip())
    unknown = codes - KNOWN_ELIGIBILITY_BLOCKING_REASONS
    if unknown:
        # A typo ("HALTD") must not silently disable exclusions: drop it loudly.
        logger.warning(
            "eligibility_hard_reasons_unknown codes=%s known=%s — ignored",
            sorted(unknown), sorted(KNOWN_ELIGIBILITY_BLOCKING_REASONS),
        )
        codes = codes - unknown
    return codes or DEFAULT_ELIGIBILITY_HARD_REASONS


@dataclass
class EligibilityFetch:
    """Outcome of fetch_eligibility.

    ``symbols`` is {symbol: (eligible, reasons)} only when status == "OK"; otherwise None
    and ``status`` names the fail-open reason (DISABLED, NOT_CONFIGURED, UNAVAILABLE,
    MISSING, STALE, MALFORMED, NON_DETERMINISTIC).
    """

    status: str
    symbols: dict[str, tuple[bool, list[str]]] | None = None
    intelligence_id: str | None = None
    record_status: str | None = None
    limitations: list[str] = field(default_factory=list)
    # Ordering / lift inputs (only set when status == "OK"): the record's server-assigned
    # recorded_at, the record it supersedes, and per-symbol halt_status (HALTED,
    # RESUMED_TODAY, NOT_HALTED, UNKNOWN) — the worker lifts a HALTED exclusion only on a
    # NEWER record that shows the symbol eligible or resumed.
    recorded_at: str | None = None
    supersedes_id: str | None = None
    halt_status: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "OK" and self.symbols is not None


def parse_eligibility_halt_status(typed: object) -> dict[str, str]:
    """{SYMBOL: halt_status} from an EligibilityAssessment typed_output. Lenient, pure.

    Entries without a string halt_status are omitted (a missing status never lifts).
    """
    if isinstance(typed, str):
        try:
            typed = json.loads(typed)
        except ValueError:
            return {}
    rows = typed.get("symbols") if isinstance(typed, dict) else None
    out: dict[str, str] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        sym, hs = row.get("symbol"), row.get("halt_status")
        if isinstance(sym, str) and sym.strip() and isinstance(hs, str) and hs.strip():
            out[sym.strip().upper()] = hs.strip().upper()
    return out


def parse_eligibility_symbols(typed: object, session_date: str) -> dict[str, tuple[bool, list[str]]]:
    """Validate an EligibilityAssessment typed_output. Raises ValueError on any malformation.

    Strict: one malformed symbol entry rejects the whole record (fail open — no
    exclusions) rather than acting on a partially understood contract.
    """
    if isinstance(typed, str):
        typed = json.loads(typed)
    if not isinstance(typed, dict):
        raise ValueError("typed_output is not an object")
    if typed.get("session_date") != session_date:
        raise LookupError(f"typed_output.session_date={typed.get('session_date')!r}")
    rows = typed.get("symbols")
    if not isinstance(rows, list):
        raise ValueError("symbols is not a list")
    out: dict[str, tuple[bool, list[str]]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("symbol entry is not an object")
        sym, eligible, reasons = row.get("symbol"), row.get("eligible"), row.get("reasons")
        if not isinstance(sym, str) or not sym.strip():
            raise ValueError("symbol missing")
        if not isinstance(eligible, bool):
            raise ValueError(f"{sym}: eligible is not a bool")
        if not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons):
            raise ValueError(f"{sym}: reasons is not a list of strings")
        out[sym.strip().upper()] = (eligible, list(reasons))
    return out


def eligibility_exclusions(
    symbols: dict[str, tuple[bool, list[str]]] | None,
    hard_reasons: frozenset[str] | set[str],
) -> dict[str, list[str]]:
    """Symbols to exclude: eligible is False AND a reason is in ``hard_reasons``. Pure.

    Returns {symbol: reasons} (all of alt-agi's reasons, for attribution).
    """
    if not symbols:
        return {}
    return {
        sym: reasons
        for sym, (eligible, reasons) in symbols.items()
        if eligible is False and any(r in hard_reasons for r in reasons)
    }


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
        # False when built without ALT_AGI_API_URL (base_url is then a placeholder).
        self.api_configured = bool(self._base)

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

    async def _get(self, path: str, params: dict[str, Any] | None = None,
                   timeout: float | None = None) -> Any:
        url = f"{self._base}{path}"
        if timeout is None:
            timeout = float(getattr(settings, "ALT_AGI_REQUEST_TIMEOUT_SECONDS", 5.0) or 5.0)
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                resp = await client.get(url, headers=self._headers(), params=params or {})
                resp.raise_for_status()
                return resp.json()
        except Exception:
            # Callers fail open (trade without intelligence); make the degradation visible.
            from app.metrics import orb_intel_fetch_failures  # noqa: PLC0415

            orb_intel_fetch_failures.labels(endpoint=path).inc()
            raise

    async def fetch_candidate_ranking(
        self,
        candidate_snapshot_id: str,
        strategy_id: str | None = None,
        session_date: str | None = None,
        bypass_miss_cache: bool = False,
    ) -> dict[str, Any] | None:
        """Retrieve applicable CandidateRanking for the given snapshot.

        Returns the ranking record dict or None if unavailable or expired.
        ``bypass_miss_cache`` re-queries when the cached value is a miss (used by the
        post-freeze fast poll); a cached ranking is still returned from cache.
        """
        if not self.enabled:
            return None

        full_ttl = int(getattr(settings, "ALT_AGI_CACHE_MAX_SECONDS", 300) or 300)
        cache_key = f"ranking:{candidate_snapshot_id}"
        if cache_key in _cache:
            cached_at, cached_val = _cache[cache_key]
            # A cached miss is retried quickly (the ranking may not be published yet);
            # a cached deterministic ranking is the decision of record for the session.
            effective_ttl = 30 if cached_val is None else full_ttl
            if (_now_utc() - cached_at).total_seconds() < effective_ttl and not (
                bypass_miss_cache and cached_val is None
            ):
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
        except Exception as exc:  # noqa: BLE001 — alt-agi input fails open (unavailable → strategy rules)
            logger.debug("Intelligence unavailable: %s", exc)
            return None

        # The deterministic ranking is the decision of record. Agent/LLM rankings are
        # advisory: logged for attribution, never used for gating or sizing, until a
        # validated experiment promotes them. (alt-agi reserves model_id="deterministic"
        # for its pipeline principal, so this cannot be claimed by another writer.)
        item: dict[str, Any]
        for item in result.get("items", []):
            if not _is_operational(item):
                continue
            typed_out = item.get("typed_output", {})
            if isinstance(typed_out, str):
                try:
                    typed_out = json.loads(typed_out)
                except Exception as exc:  # noqa: BLE001 — alt-agi input fails open; malformed item is skipped
                    logger.debug("ranking typed_output unparseable: %s", exc)
                    typed_out = {}
            if not isinstance(typed_out, dict):
                continue
            if typed_out.get("candidate_snapshot_id") != candidate_snapshot_id:
                continue
            model_id = item.get("model_id", "")
            if model_id == "deterministic":
                record: dict[str, Any] = item
                _cache[cache_key] = (_now_utc(), record)
                return record
            logger.info(
                "intel_advisory_ranking_ignored snapshot=%s model_id=%s intelligence_id=%s",
                candidate_snapshot_id, model_id or "<missing>", item.get("intelligence_id"),
            )

        _cache[cache_key] = (_now_utc(), None)
        return None

    def get_candidate_tiers(
        self,
        candidates: list[dict[str, Any]],
        ranking_record: dict[str, Any] | None,
        threshold: float = DEFAULT_GATE_THRESHOLD,
    ) -> dict[str, str]:
        """Classify each candidate as 'approved', 'doubtful', or 'unranked'.

        'approved'  — contextual_rank / n <= threshold. Full baseline size.
        'doubtful'  — contextual_rank / n >  threshold. In active_paper mode the
                      position is sized at 50% of baseline (never skipped).
                      In shadow mode the tier is recorded for research only.
        'unranked'  — not in the ranking, or rank missing/invalid. Full baseline size.

        Rule (identical to alt-agi's ``tier`` field in deterministic.py, which
        uses ``contextual_rank / n_ranked <= 0.50``):

          approved  iff  0 < threshold < 1  and  contextual_rank / n <= threshold
          threshold <= 0  → gate disabled: every ranked symbol is 'approved'
          threshold >= 1  → every ranked symbol is 'approved'

        n is the number of entries in the ranking. Consequences at threshold=0.5:
          n=1  → rank 1 is doubtful (1/1 > 0.5). A lone candidate is sized at 50%
                 in active_paper; the ranking carries no relative information,
                 so this errs on the side of less risk and matches alt-agi.
          n=2  → rank 1 approved, rank 2 doubtful.
          n=3  → only rank 1 approved (2/3 > 0.5).
          ties → symbols sharing a contextual_rank always receive the same tier.

        If ranking_record is None or not operational, all candidates return
        'unranked' and all proceed normally (fail-open).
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
            except Exception as exc:  # noqa: BLE001 — alt-agi input fails open; all symbols stay unranked
                logger.debug("ranking typed_output unparseable (tiers): %s", exc)
                return tiers
        rankings = typed.get("rankings", []) if isinstance(typed, dict) else []
        if not rankings:
            return tiers

        n = len(rankings)
        gate_disabled = threshold <= 0.0 or threshold >= 1.0

        for rec in rankings:
            sym = rec.get("symbol")
            rank = rec.get("contextual_rank")
            if (
                not sym
                or sym not in tiers
                or isinstance(rank, bool)
                or not isinstance(rank, int)
                or rank < 1
            ):
                continue
            if gate_disabled or rank / n <= threshold:
                tiers[sym] = "approved"
            else:
                tiers[sym] = "doubtful"

        return tiers

    def get_ranking_details(
        self,
        ranking_record: dict[str, Any] | None,
    ) -> dict[str, dict[str, Any]]:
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
            except Exception as exc:  # noqa: BLE001 — alt-agi input fails open; no per-symbol details
                logger.debug("ranking typed_output unparseable (details): %s", exc)
                return {}
        rankings = typed.get("rankings", []) if isinstance(typed, dict) else []
        details: dict[str, dict[str, Any]] = {}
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
    def get_model_tier(ranking_record: dict[str, Any] | None) -> str:
        """Return 'agent' if Hermes/LLM ran, 'deterministic' otherwise."""
        if not ranking_record:
            return "deterministic"
        model_id = ranking_record.get("model_id", "deterministic") or "deterministic"
        return "deterministic" if model_id == "deterministic" else "agent"

    async def fetch_market_regime(
        self,
        strategy_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Fetch the deterministic MarketRegimeAssessment from alt-agi.

        Returns the typed_output dict with direction, tail_scenarios, etc.
        or None if unavailable. Fail-open.

        Only records with model_id == "deterministic" are accepted (alt-agi reserves
        that model_id for its pipeline principal), exactly like fetch_candidate_ranking:
        the regime scales position size in active_paper, so an agent/LLM record must
        never become the decision of record. Superseded records are requested too
        (exclude_superseded=false) because an agent record may supersede the
        deterministic one; a deterministic record superseded by a newer
        deterministic record (premarket → opening regime) is skipped.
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
                    "exclude_superseded": "false",
                    "limit": 20,
                },
            )
            items = [i for i in result.get("items", []) if isinstance(i, dict)]
            deterministic = [i for i in items if i.get("model_id") == "deterministic"]
            superseded = {i.get("supersedes_id") for i in deterministic if i.get("supersedes_id")}
            for item in items:  # alt-agi orders by recorded_at DESC
                if item.get("model_id") != "deterministic":
                    logger.info(
                        "intel_advisory_regime_ignored model_id=%s intelligence_id=%s",
                        item.get("model_id") or "<missing>", item.get("intelligence_id"),
                    )
                    continue
                if item.get("intelligence_id") in superseded or not _is_operational(item):
                    continue
                typed = item.get("typed_output", {})
                if isinstance(typed, str):
                    try:
                        typed = json.loads(typed)
                    except Exception as exc:  # noqa: BLE001 — alt-agi input fails open; no regime
                        logger.debug("market_regime typed_output unparseable: %s", exc)
                        return None
                return typed if isinstance(typed, dict) else None
            return None
        except Exception as exc:  # noqa: BLE001 — alt-agi input fails open; no regime
            logger.debug("market_regime fetch failed: %s", exc)
            return None


    async def fetch_eligibility(self, session_date: str) -> EligibilityFetch:
        """Fetch today's deterministic EligibilityAssessment from alt-agi.

        Independent of the consumer mode (eligibility is a hard exclusion filter gated by
        ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS, like the premarket scan it assesses). Reads
        GET /v1/intelligence (the record, with model_id and supersession) rather than
        /v1/market-data/eligibility, whose unpublished fallback is computed on demand and
        carries no producer. Only model_id == "deterministic" records are accepted, the
        same rule as fetch_market_regime / fetch_candidate_ranking. The record must be
        for ``session_date`` (context and typed_output), PUBLIC_OBSERVATION, unexpired,
        and status COMPLETE or INSUFFICIENT_DATA (halts feed down: split/liquidity codes
        are still valid, HALTED simply cannot appear).

        Never raises: every failure is a non-OK status (caller fails open).
        """
        if not self.api_configured:
            return EligibilityFetch(status="NOT_CONFIGURED")
        try:
            result = await self._get(
                "/v1/intelligence",
                {
                    "typed_output_type": "EligibilityAssessment",
                    "strategy_id": self._strategy_id,
                    "environment": str(getattr(settings, "ENVIRONMENT", "paper")),
                    "session_date": session_date,
                    "exclude_expired": "true",
                    "exclude_fixtures": "true",
                    "exclude_superseded": "false",
                    "limit": 20,
                },
            )
        except Exception as exc:  # noqa: BLE001 — alt-agi input fails open; UNAVAILABLE carries the error
            return EligibilityFetch(status="UNAVAILABLE", limitations=[f"fetch failed: {exc!r}"])
        try:
            items = [i for i in (result or {}).get("items", []) if isinstance(i, dict)]
        except AttributeError:
            return EligibilityFetch(status="MALFORMED", limitations=["response is not an object"])
        if not items:
            return EligibilityFetch(status="MISSING")

        deterministic = [i for i in items if i.get("model_id") == "deterministic"]
        superseded = {i.get("supersedes_id") for i in deterministic if i.get("supersedes_id")}
        fallback = EligibilityFetch(status="MISSING")
        for item in items:  # alt-agi orders by recorded_at DESC
            iid = item.get("intelligence_id")
            if item.get("model_id") != "deterministic":
                logger.info(
                    "intel_advisory_eligibility_ignored model_id=%s intelligence_id=%s",
                    item.get("model_id") or "<missing>", iid,
                )
                if fallback.status == "MISSING":
                    fallback = EligibilityFetch(status="NON_DETERMINISTIC", intelligence_id=iid)
                continue
            if iid in superseded:
                continue
            raw_ctx = item.get("context")
            ctx: dict[str, Any] = raw_ctx if isinstance(raw_ctx, dict) else {}
            if ctx.get("session_date") != session_date:
                fallback = EligibilityFetch(
                    status="STALE", intelligence_id=iid,
                    limitations=[f"record session_date={ctx.get('session_date')!r}"],
                )
                continue
            if ctx.get("source_type") != "PUBLIC_OBSERVATION":
                continue
            if item.get("status") not in _ELIGIBILITY_ACCEPTED_STATUSES:
                fallback = EligibilityFetch(
                    status="UNAVAILABLE", intelligence_id=iid, record_status=item.get("status"),
                )
                continue
            if not _not_expired(item):
                fallback = EligibilityFetch(status="STALE", intelligence_id=iid,
                                            limitations=["record expired"])
                continue
            try:
                symbols = parse_eligibility_symbols(item.get("typed_output"), session_date)
            except LookupError as exc:
                return EligibilityFetch(status="STALE", intelligence_id=iid, limitations=[str(exc)])
            except (ValueError, TypeError) as exc:
                return EligibilityFetch(status="MALFORMED", intelligence_id=iid,
                                        limitations=[str(exc)])
            lims = item.get("limitations")
            rec_at, sup = item.get("recorded_at"), item.get("supersedes_id")
            return EligibilityFetch(
                status="OK",
                symbols=symbols,
                intelligence_id=iid,
                record_status=item.get("status"),
                limitations=[str(x) for x in lims] if isinstance(lims, list) else [],
                recorded_at=rec_at if isinstance(rec_at, str) else None,
                supersedes_id=sup if isinstance(sup, str) else None,
                halt_status=parse_eligibility_halt_status(item.get("typed_output")),
            )
        return fallback

    async def fetch_catalyst_vetoes(self, session_date: str, symbols: list[str]) -> dict[str, list[str]]:
        """GET /v1/market-data/catalyst-vetoes → {SYMBOL: [reason, ...]} for vetoed symbols.

        Skip-only input for the catalyst_veto lever. Raises on transport / HTTP / shape
        errors (the caller fails open: no veto). Symbols alt-agi could not check are
        not vetoed (alt-agi status UNAVAILABLE).
        """
        if not self.api_configured:
            raise RuntimeError("ALT_AGI_API_URL not configured")
        syms = sorted({str(s).upper() for s in symbols if s})[:30]
        if not syms:
            return {}
        timeout = float(getattr(settings, "ALT_AGI_CATALYST_VETO_TIMEOUT_SECONDS", 20.0) or 20.0)
        body = await self._get("/v1/market-data/catalyst-vetoes",
                               {"session_date": session_date, "symbols": ",".join(syms)},
                               timeout=timeout)
        per = body.get("symbols") if isinstance(body, dict) else None
        if not isinstance(per, dict):
            raise ValueError("malformed catalyst-vetoes response: no symbols map")
        out: dict[str, list[str]] = {}
        for sym, row in per.items():
            s = str(sym).upper()
            if s in syms and isinstance(row, dict) and row.get("veto") is True:
                reasons = row.get("reasons")
                # bounded: reasons go into session_stats (rewritten every minute) and
                # orb_signals.decision
                out[s] = sorted({str(r)[:40] for r in reasons if str(r)})[:8] if isinstance(
                    reasons, list) else []
        return out

    async def fetch_market_data_record(self, kind: str, session_date: str) -> dict[str, Any]:
        """GET /v1/market-data/{eligibility|event-calendar}?session_date= (published path).

        LOG-ONLY input (app/orb_event_risk_log.py): never used for gating or sizing.
        ``live=true`` is never sent. Raises on transport/HTTP errors — the caller
        (log_event_risk) bounds it with a timeout and fails open.
        """
        if kind not in ("eligibility", "event-calendar"):
            raise ValueError(f"unsupported market-data record: {kind!r}")
        if not self.api_configured:
            raise RuntimeError("ALT_AGI_API_URL not configured")
        body = await self._get(f"/v1/market-data/{kind}", {"session_date": session_date})
        if not isinstance(body, dict):
            raise ValueError(f"malformed {kind} response: {type(body).__name__}")
        return body

async def record_attribution(
    db_session: AsyncSession,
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
        logger.warning("Attribution recording failed (non-fatal): %s", exc, exc_info=True)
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
        consumer = IntelligenceConsumer(
            base_url=base_url or "http://localhost:8090",
            api_token=api_token,
            mode="disabled",
            installation_id=installation_id,
        )
        consumer.api_configured = bool(base_url)
        return consumer

    threshold = resolve_gate_threshold(getattr(settings, "ALT_AGI_GATE_THRESHOLD", None))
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
