"""Live account equity (account scale): source + per-experiment pin."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx

from backtest.experiment_runner.claims import SAFE_ID, Claim, ClaimError
from backtest.experiment_runner.common import (
    LABEL,
    STATE_DIR,
    EquityPinMissing,
    EquityUnavailable,
    _write_json,
)

# ---------------------------------------------------------------------------
# Live account equity (account scale): source + per-experiment pin
# ---------------------------------------------------------------------------
#
# Source: the alt-backend api pod's read-only GET /api/v1/live/account (127.0.0.1:18849 on
# the deploy host). It proxies Alpaca's GET /v2/account — the account whose equity live
# sizes from (orb_portfolio.effective_equity; no capital ceiling is configured). The runner
# never talks to Alpaca itself and gets no new write power: the endpoint is read-only and
# authenticated with the reader key (vault_agent_api_key, AGENT_API_KEY on the pods). The
# reader export (/api/v1/intelligence-export) and alt-agi PORTFOLIO snapshots carry no
# equity ("Account equity requires Alpaca API"), so they cannot serve.

EQUITY_URL_ENV = "ALTOGUARDA_API_URL"            # default http://127.0.0.1:18849
EQUITY_KEY_ENV = "ALTOGUARDA_API_READER_KEY"     # = vault_agent_api_key
EQUITY_PATH = "/api/v1/live/account"
EQUITY_PIN_DIR = "equity-pins"


def parse_account_equity(payload: Any, now: datetime,
                         is_trading_day: Callable[[date], bool]) -> tuple[Decimal, str]:
    """Validate a /api/v1/live/account body → (equity, as_of). Raises EquityUnavailable.

    Requires status == "ACTIVE" and a positive finite equity. Freshness cannot be judged:
    the pod stamps ``as_of`` with its own fetch time (it proxies Alpaca live), so a stale
    upstream value is indistinguishable from a fresh one — the guarantees are only that the
    pod answered 200 now with an ACTIVE account. ``as_of`` is recorded as provenance."""
    if not isinstance(payload, dict):
        raise EquityUnavailable("account response is not an object")
    status = payload.get("status")
    if status != "ACTIVE":
        raise EquityUnavailable(f"account status {status!r} is not ACTIVE")
    try:
        eq = Decimal(str(payload.get("equity")))
    except (InvalidOperation, ValueError) as exc:
        raise EquityUnavailable(f"equity {payload.get('equity')!r} is not a number") from exc
    if not eq.is_finite() or eq <= 0:
        raise EquityUnavailable(f"equity {eq} is not positive")
    as_of = str(payload.get("as_of") or now.isoformat())
    return eq.quantize(Decimal("0.01")), as_of


def fetch_live_equity(now: datetime, is_trading_day: Callable[[date], bool], *,
                      transport: httpx.BaseTransport | None = None) -> tuple[Decimal, str]:
    """Read the live paper account equity from the api pod (see the block comment)."""
    key = os.environ.get(EQUITY_KEY_ENV, "").strip()
    if not key:
        raise EquityUnavailable(f"{EQUITY_KEY_ENV} is not set (the api pod's reader key)")
    base = os.environ.get(EQUITY_URL_ENV, "http://127.0.0.1:18849").rstrip("/")
    try:
        with httpx.Client(timeout=15.0, transport=transport) as c:
            r = c.get(base + EQUITY_PATH, headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError as exc:
        raise EquityUnavailable(f"{base}{EQUITY_PATH} unreachable: "
                                f"{type(exc).__name__}") from exc
    if r.status_code != 200:
        raise EquityUnavailable(f"{base}{EQUITY_PATH} answered HTTP {r.status_code}",
                                http_status=r.status_code)
    try:
        payload = r.json()
    except ValueError as exc:
        raise EquityUnavailable("account response is not JSON") from exc
    return parse_account_equity(payload, now, is_trading_day)


def _default_pin_dir() -> Path:
    state: Path = STATE_DIR
    return state / EQUITY_PIN_DIR


def _pin_path(pin_dir: Path, experiment_id: str) -> Path:
    if not SAFE_ID.match(experiment_id):
        raise ClaimError(f"unsafe experiment_id {experiment_id!r}")
    return pin_dir / f"{experiment_id}.json"


def load_equity_pin(pin_dir: Path, experiment_id: str) -> dict[str, Any] | None:
    path = _pin_path(pin_dir, experiment_id)
    if not path.exists():
        return None
    raw: dict[str, Any] = json.loads(path.read_text())
    eq = Decimal(str(raw["equity"]))
    if not eq.is_finite() or eq <= 0:
        raise EquityPinMissing(f"equity pin {path} is invalid ({eq})")
    return raw


def resolve_account_equity(claim: Claim, *, pin_dir: Path, now: datetime,
                           is_trading_day: Callable[[date], bool],
                           fetch: Callable[[], tuple[Decimal, str]]) -> tuple[Decimal, str]:
    """The equity this experiment is sized at: its pin when one exists (every phase), else
    — primary, or a v1.7 forward run — the live equity now, pinned before any engine run.
    A replication without a pin fails closed (never a silent $100k fallback): it must be
    sized exactly like its primary.

    Forward runs reuse the experiment's pin when this runner pinned one at the primary;
    otherwise (primary ran elsewhere / before equity pinning) the live equity is pinned at
    the FIRST forward claim and every later forward window of that experiment reuses it,
    so successive forward results stay comparable. Both arms of a run always share it."""
    pin = load_equity_pin(pin_dir, claim.experiment_id)
    if pin is not None:
        eq = Decimal(str(pin["equity"]))
        return eq, (f"account equity {eq} pinned {pin.get('pinned_at')} (live as_of "
                    f"{pin.get('as_of')}, {pin.get('source')}); compounding off")
    if claim.phase == "replication":
        raise EquityPinMissing(
            f"no equity pinned for {claim.experiment_id} (its primary ran elsewhere or "
            f"before equity pinning); the {claim.phase} cannot be sized like the primary")
    eq, as_of = fetch()
    rec = {"experiment_id": claim.experiment_id, "equity": str(eq), "as_of": as_of,
           "source": f"api {EQUITY_PATH}", "pinned_at": now.isoformat(), "label": LABEL,
           "pinned_by_phase": claim.phase}
    _write_json(_pin_path(pin_dir, claim.experiment_id), rec)
    return eq, (f"account equity {eq} pinned {rec['pinned_at']} (live as_of {as_of}, "
                f"{rec['source']}); compounding off")
