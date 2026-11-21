"""AR-001/002/004: isolated Paper reference publication. No order transport.

One POSIX store, one lock per account/asset. Only a successful refresh may
make today's immutable record visible. The serving principal needs only read
access to the store; it does not need access to evidence or Paper credentials.
"""

import fcntl
import hashlib
import json
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from uuid import UUID


def utcnow() -> datetime:
    return datetime.now(UTC)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _encode(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("DUPLICATE_KEY")
    return row


def _id(value: str) -> str:
    if str(UUID(value)) != value:
        raise ValueError("INVALID_UUID")
    return value


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path: Path, raw: bytes, *, immutable: bool = False) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
            if immutable:
                os.link(tmp, path)  # exclusive, complete file or nothing
            else:
                os.replace(tmp, path)
            _sync_dir(path.parent)
        finally:
            tmp.unlink(missing_ok=True)


@contextmanager
def _writer(root: Path, native: str, asset: str) -> Iterator[Path]:
    dest = root / f"{_id(native)}_{_id(asset)}"
    dest.mkdir(mode=0o700, exist_ok=True)
    _sync_dir(root)
    with (dest / "lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield dest


def _day_path(dest: Path, day: date) -> Path:
    return dest / (day.isoformat() + ".json")


def _revoke(dest: Path, day: date) -> None:
    path = dest / (day.isoformat() + ".withdrawn")
    if not path.exists():
        _write(path, b"WITHDRAWN\n", immutable=True)


def withdraw(root: Path, native: str, asset: str, day: date) -> None:
    """Terminal for this dated identity, even before first publication."""
    with _writer(root, native, asset) as dest:
        _revoke(dest, day)


def _evidence(blobs: Path, digest: str) -> None:
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("INVALID_EVIDENCE_DIGEST")
    with (blobs / digest).open("rb") as stream:
        if not stream.read(1):
            raise ValueError("EMPTY_EVIDENCE")
        stream.seek(0)
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError("EVIDENCE_MISMATCH")


def _qualified(
    packet: Path,
    approved_sha: str,
    blobs: Path,
    native: str,
    asset: str,
    now: datetime,
    *,
    mechanical: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    from app.services.instrument_underwriting import AaplProbeRecord, RecordV2, rate_checks

    with packet.open("rb") as f:
        raw = f.read(32_769)
    if len(raw) > 32_768 or _sha(raw) != approved_sha:
        raise ValueError("QUALIFICATION_PIN_MISMATCH")
    obj = json.loads(raw, object_pairs_hook=_unique)
    reviews = (
        "completeAccountScheduleReview",
        "gridReview",
        *(("commonStockIdentityReview",) if mechanical else ("licensedGicsReview",)),
    )
    if set(obj) != {"record", *reviews}:
        raise ValueError("QUALIFICATION_REQUIRED")
    for k in reviews:
        _evidence(blobs, obj[k])
    row = obj["record"]
    if not all(
        isinstance(row.get(k), str) and "T" in row[k]
        for k in (
            "effectiveAt",
            "validUntil",
            "feeAsOf",
            "tickAsOf",
            *(() if mechanical else ("sectorAsOf",)),
        )
    ):
        raise ValueError("ISO_TIMESTAMPS_REQUIRED")
    r = AaplProbeRecord.model_validate(row) if mechanical else RecordV2.model_validate(row)
    if (r.native, r.asset) != (native, asset) or not re.fullmatch(
        "[A-Z][A-Z0-9.-]{0,15}", r.symbol
    ):
        raise ValueError("REFERENCE_IDENTITY_MISMATCH")
    start = datetime.combine(now.date(), time(), UTC)
    if not (
        r.tickAsOf
        and all(
            start <= t <= r.effectiveAt
            for t in (r.feeAsOf, r.tickAsOf, *(() if mechanical else (r.sectorAsOf,)))
        )
        and r.effectiveAt <= now < r.validUntil <= start + timedelta(days=1)
    ):
        raise ValueError("REFERENCE_NOT_CURRENT")
    if Decimal(r.maxEntryNotionalUsd) < 5000 or Decimal(row["priceTickUsd"]) != Decimal("0.01"):
        raise ValueError("REFERENCE_SCOPE_INVALID")
    rate_checks(r.feeRates)  # type: ignore[no-untyped-call]
    for k in (
        "feeEvidenceSha256",
        "tickEvidenceSha256",
        *(() if mechanical else ("sectorEvidenceSha256",)),
    ):
        _evidence(blobs, row[k])
    if (r.regulatoryTickUsd is None) != (r.regulatoryTickRef is None):
        raise ValueError("INCOMPLETE_REGULATORY_TICK")
    if r.regulatoryTickRef is not None:
        _evidence(blobs, r.regulatoryTickRef)
        inc = Decimal(str(r.regulatoryTickUsd))
        if inc <= 0 or Decimal("0.01") % inc:
            raise ValueError("INCOMPATIBLE_REGULATORY_TICK")
    body = _encode(row)
    if len(body) > 8192:
        raise ValueError("REFERENCE_TOO_LARGE")
    return body, row


async def _native(native: str, asset: str, row: dict[str, Any]) -> dict[str, Any]:
    from app.brokers import alpaca_paper as paper

    account = await paper.read("/account")  # type: ignore[no-untyped-call]
    paper.check_identity(account, native)  # type: ignore[no-untyped-call]
    flags = ("trading_blocked", "account_blocked", "trade_suspended_by_user")
    if account.get("status") != "ACTIVE" or any(account.get(k) is not False for k in flags):
        raise ValueError("ACCOUNT_INELIGIBLE")
    a = await paper.read("/assets/" + asset)  # type: ignore[no-untyped-call]
    if (
        a.get("id") != asset
        or a.get("symbol") != row["symbol"]
        or a.get("class") != "us_equity"
        or a.get("status") != "active"
        or a.get("tradable") is not True
        or a.get("exchange") not in {"NYSE", "NASDAQ", "ARCA", "AMEX", "BATS", "NYSEARCA"}
    ):
        raise ValueError("ASSET_INELIGIBLE")
    increment = a.get("price_increment")
    if increment is not None:
        inc = str(increment)
        if (
            not re.fullmatch(r"(0|[1-9][0-9]{0,19})(\.[0-9]{1,18})?", inc)
            or Decimal(inc) <= 0
            or Decimal(row["priceTickUsd"]) % Decimal(inc)
        ):
            raise ValueError("INCOMPATIBLE_NATIVE_GRID")
    return {
        "account": {k: account[k] for k in ("id", "status", *flags)},
        "asset": {k: a[k] for k in ("id", "symbol", "class", "status", "tradable", "exchange")},
        "nativePriceIncrement": None if increment is None else str(increment),
    }


async def refresh(
    root: Path,
    native: str,
    asset: str,
    *,
    packet: Path,
    approved_sha: str,
    blobs: Path,
    clock: Callable[[], datetime] = utcnow,
    mechanical: bool = False,
) -> str:
    """One standalone writer CLI per refresh; serialize with withdraw across processes."""
    if mechanical:
        root = root / "aapl-probe"
        root.mkdir(mode=0o700, exist_ok=True)
    with _writer(root, native, asset) as dest:
        state = dest / "state"
        now = clock().astimezone(UTC)
        day = now.date()
        prior = json.loads(state.read_bytes()) if state.exists() else {}
        watermark = max(day.isoformat(), prior.get("day", ""))
        pending = prior.copy() if prior.get("day") == watermark else {}
        pending.update(day=watermark, ready=False)
        _write(state, _encode(pending))
        if watermark != day.isoformat() or (dest / f"{day}.withdrawn").exists():
            raise ValueError("DAY_ROLLBACK_OR_WITHDRAWN")
        body, row = _qualified(
            packet, approved_sha, blobs, native, asset, now, mechanical=mechanical
        )
        sha = _sha(body)
        path = _day_path(dest, day)
        if pending.get("sha256") and not path.exists():
            raise ValueError("ARCHIVE_MISSING")
        if prior.get("day") == str(day) and prior.get("sha256", sha) != sha:
            _revoke(dest, day)
            raise ValueError("DAILY_RECORD_CONFLICT")
        if path.exists() and json.loads(path.read_bytes())["sha256"] != sha:
            _revoke(dest, day)
            raise ValueError("DAILY_RECORD_CONFLICT")
        try:
            facts = await _native(native, asset, row)
        except ValueError:
            if path.exists():
                _revoke(dest, day)
            raise
        observed = clock().astimezone(UTC)
        if not now <= observed < datetime.fromisoformat(row["validUntil"]):
            raise ValueError("REFERENCE_EXPIRED_OR_CLOCK_ROLLBACK")
        if not path.exists():
            _write(
                path,
                _encode(
                    {
                        "sha256": sha,
                        "record": row,
                        "qualificationSha256": approved_sha,
                        "nativeFacts": facts,
                        "nativeObservedAt": observed.isoformat(),
                    }
                ),
                immutable=True,
            )
        elif _encode(json.loads(path.read_bytes())["record"]) != body:
            raise ValueError("ARCHIVE_INTEGRITY_FAILURE")
        _write(state, _encode({"day": str(day), "ready": True, "sha256": sha}))
        return sha


def lookup(
    root: Path, native: str, asset: str, day: date, etag: str | None, now: datetime
) -> tuple[int, bytes, str | None]:
    dest = root / f"{_id(native)}_{_id(asset)}"
    if day != now.astimezone(UTC).date() or not dest.exists():
        return 404, b"", None
    # No serve during validation or withdrawal. Shared lock also prevents
    # mixing a pre-refresh state with a post-refresh archive/withdrawal.
    with (dest / "lock").open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return 503, b"", None
        if (dest / f"{day}.withdrawn").exists():
            return 410, b"", None
        state = json.loads((dest / "state").read_bytes())
        if state["day"] != str(day) or state["ready"] is not True:
            return 404, b"", None
        archive = json.loads(_day_path(dest, day).read_bytes())
        row = archive["record"]
        body = _encode(row)
        sha = _sha(body)
        if sha != archive["sha256"] or sha != state["sha256"]:
            raise ValueError("ARCHIVE_INTEGRITY_FAILURE")
        if (
            not datetime.fromisoformat(row["effectiveAt"])
            <= now
            < datetime.fromisoformat(row["validUntil"])
        ):
            return 410, b"", None
        tag = f'"{sha}"'
        return (304, b"", tag) if etag == tag else (200, body, tag)
