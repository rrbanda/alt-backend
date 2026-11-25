"""AR-001/002/004: verified-subset underwriting for the local Paper sleeve."""

import hashlib
import json
import re
from datetime import UTC, timedelta
from decimal import Decimal as D
from pathlib import Path

from app.brokers import alpaca_paper as p
from app.config import settings
from app.research import alt_mom as m
from app.research.decisions import digest
from app.services import aapl_public_reserve as public

VERSION = "ALT_MOM_PAPER_VERIFIED_SUBSET_V2"
BUCKET = "ALL_STRATEGY_EXPOSURE"


def check_batch(book, rows):
    if set(book.sectorExposure) - {BUCKET}:
        raise ValueError("AGGREGATE_BUCKET_CHANGED")
    used = D(book.sectorExposure.get(BUCKET, 0))
    if not used.is_finite() or used < 0:
        raise ValueError("EXPOSURE_UNKNOWN")
    for r in rows:
        if not r["units"]:
            continue
        if r.get("sector") != BUCKET or r["units"] < 0 or D(r["limit"]) <= 0:
            raise ValueError("AGGREGATE_BUCKET_CHANGED")
        used += r["units"] * D(r["limit"])
        if used > min(D(8750), D(book.equity) * D(".35")):
            raise ValueError("AGGREGATE_LIMIT_EXCEEDED")


def handoff_exposure(plans, snap, external):
    """Reserve every still-open plan's original unfilled capacity at limit.
    Over-reserve a canceled remainder rather than reuse it during handoff."""
    legacy = snap.get("legacyLot")
    extra = D(0)
    if legacy:
        if not plans or any(
            digest(p.get("legacyCommissioning")) != snap.get("ownerPartitionRef")
            or p["legacyCommissioning"]["asset"] != legacy["asset"]
            or p["asset"] == legacy["asset"]
            for p in plans
        ):
            raise ValueError("UNKNOWN_LEGACY_HANDOFF")
        extra = D(legacy["mark"])
        snap = snap | dict(
            positions=[p for p in snap["positions"] if p["asset_id"] != legacy["asset"]],
            orders=[o for o in snap["orders"] if o["id"] not in legacy["working"]],
        )
    positions = {x["asset_id"]: x for x in snap["positions"]}
    if len(positions) != len(snap["positions"]):
        raise ValueError("DUPLICATE_NATIVE_POSITION")
    active = {}
    exposure = extra
    for plan in plans:
        asset = plan["asset"]
        if asset in active or asset in external or plan["underwriting"].get("feePolicy") != VERSION:
            raise ValueError("UNKNOWN_SLEEVE_OWNER")
        active[asset] = plan
        pos = positions.get(asset)
        qty, value = (D(pos["qty"]), D(pos["market_value"])) if pos else (D(0), D(0))
        units, limit = D(plan["units"]), D(plan["limit"])
        if (
            not 0 <= qty <= units
            or qty != int(qty)
            or limit <= 0
            or (pos and (value <= 0 or pos["symbol"] != plan["symbol"]))
        ):
            raise ValueError("UNKNOWN_SLEEVE_EXPOSURE")
        exposure += value + (units - qty) * limit
    buyers = set()
    for order in snap["orders"]:
        if order["side"] != "buy":
            continue
        asset = order["asset_id"]
        if asset not in active or asset in buyers:
            raise ValueError("UNKNOWN_BUY_COMMITMENT")
        plan = active[asset]
        expected = (
            "mom-" + digest([plan["scope"], plan["account"], plan["id"], "ENTRY", "entry"])[:40]
        )
        if (
            order["client_order_id"] != expected
            or D(order["qty"]) != plan["units"]
            or D(order["limit_price"]) != D(plan["limit"])
            or order["symbol"] != plan["symbol"]
        ):
            raise ValueError("UNKNOWN_BUY_COMMITMENT")
        buyers.add(asset)
    if set(positions) - set(active) - set(external) or any(
        o["asset_id"] not in active for o in snap["orders"]
    ):
        raise ValueError("FOREIGN_POSITION_OR_ORDER")
    return exposure


def directory(batch):
    from scripts.capture_momentum_session import listing

    def blob(ref):
        if not re.fullmatch("[0-9a-f]{64}", ref):
            raise ValueError("DIRECTORY_REF_INVALID")
        raw = (Path(settings.ALT_MOM_SCAN_ARCHIVE) / "sources" / ref).read_bytes()
        if hashlib.sha256(raw).hexdigest() != ref:
            raise ValueError("DIRECTORY_HASH_CHANGED")
        return raw

    row = json.loads(blob(batch.universeRef))
    if (
        p.stamp(row["observedAt"]) != batch.universeAsOf
        or batch.universeAsOf.astimezone(m.ET).date() != batch.session
    ):
        raise ValueError("UNIVERSE_ASOF_CHANGED")
    one, two = row["directories"]
    names = listing(blob(one), False, batch.session) | listing(blob(two), True, batch.session)
    eligible = row["eligible"]
    if len(set(eligible.values())) != len(eligible):
        raise ValueError("AMBIGUOUS_FREE_UNIVERSE")
    return {s: a for s, a in eligible.items() if s in names}


async def terms(native, asset, symbol, now, eligible, source):
    if (
        settings.TRADING_MODE != "PAPER"
        or settings.ENVIRONMENT != "paper"
        or eligible.get(symbol) != asset
        or native != settings.MOMENTUM_VALIDATION_ACCOUNT_ID
    ):
        raise ValueError("FREE_PAPER_IDENTITY_UNVERIFIED")
    account = await p.read("/account")
    p.check_identity(account, native)
    if account.get("status") != "ACTIVE" or any(
        account.get(k) is not False
        for k in ("account_blocked", "trading_blocked", "trade_suspended_by_user")
    ):
        raise ValueError("ACCOUNT_INELIGIBLE")
    a = await p.read("/assets/" + asset)
    name = a.get("name", "").lower()
    if (
        a.get("id") != asset
        or a.get("symbol") != symbol
        or a.get("tradable") is not True
        or a.get("class") != "us_equity"
        or a.get("status") != "active"
        or a.get("exchange")
        not in {"NASDAQ", "NYSE", "AMEX", "ARCA", "BATS", "NYSEARCA", "NYSEAMERICAN"}
        or not re.search(r"\b(common (?:stock|shares)|ordinary shares?)\b", name)
        or re.search(r"\b(depositary|preferred|warrants?|rights?|units?|notes?|fund|etn)\b", name)
    ):
        raise ValueError("COMMON_SHARE_IDENTITY_UNVERIFIED")
    inc = D(str(a.get("price_increment") or ".01"))
    if not inc.is_finite() or inc <= 0 or D(".01") % inc:
        raise ValueError("GRID_CONFLICT")
    at, grid = await public.sources(now)
    return dict(
        native=native,
        asset=asset,
        symbol=symbol,
        eligible=True,
        tradable=True,
        nativeRef=digest([source, asset, symbol, name, a["exchange"], now.isoformat()]),
        sector=BUCKET,
        sectorRef=VERSION,
        feePolicy=VERSION,
        accountFeePlan="UNVERIFIED",
        feeScope="STRESS_RESERVE_ESTIMATE",
        feeModel="STRESS_2X_SELL_V1",
        feeRates=public.rates(),
        feeRef="sha256:" + public.PDF_HASH,
        tickUsd=".01",
        tickEvidenceSha256=grid,
        gridBasis="ALPACA_COMPATIBLE_ORDER_GRID",
        maxEntryNotionalUsd="5000",
        sourceObservedAt=at.isoformat(),
        validUntil=min(
            now + timedelta(seconds=60),
            at + timedelta(hours=1),
            now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            + timedelta(days=1),
        ).isoformat(),
    )


def conservative_cost(snap, base, reserve):
    """Downside hold only. Never attribute account-level posting to a trade."""
    seen = {}
    for r in snap["activities"]:
        if not r["activity_type"].startswith("FEE"):
            continue
        if r["date"] < p.stamp(base["at"]).astimezone(m.ET).date().isoformat():
            continue
        cost = -D(r["net_amount"])
        if (
            r.get("currency") != "USD"
            or r.get("status") != "executed"
            or not cost.is_finite()
            or cost < 0
        ):
            raise ValueError("ACCOUNT_FEE_UNRESOLVED")
        if r["id"] in seen:
            raise ValueError("DUPLICATE_FEE")
        seen[r["id"]] = cost
    return max(D(reserve), sum(seen.values(), D(0)))
