"""Post-fill GET-only successor to the consumed smoke worker. No dispatch path."""

import asyncio
import json
import sys

from sqlalchemy import text

from app.brokers import alpaca_paper as p
from app.brokers.mechanical_reader import ReceiptReader
from app.services import spy_smoke as m


async def observe():
    async with m.sessions() as db:
        b, ref, entry = (
            await db.execute(
                text("""select a.body,a.ref,e.body from spy_smoke_approval a
        join spy_smoke_events e on e.ref=a.ref and e.event='ENTRY'
        where native=:n and issuer='alt_paper_control'"""),
                {"n": m.s.MOMENTUM_VALIDATION_ACCOUNT_ID},
            )
        ).one()
    cid = "spy-" + ref[:40]
    if m.digest(b) != ref or cid != entry["client"]:
        raise ValueError("ENTRY_BINDING_CHANGED")
    if b["profile"] == m.BOUNDED:
        b = b | {k: entry["terms"][k] for k in ("limit", "stop", "target", "cash", "quoteAt")}
    r = ReceiptReader()
    try:
        p.check_identity(await r("/account"), b["native"])
        parent = await r.parent(cid)
        direct = await m.child_reads(r, parent)
        book = await m.account_sample(b["native"])
        from app.services.spy_target_reprice import observe_chain

        async with m.sessions() as db:
            obs = await observe_chain(db, ref, b, r, parent, book, direct)
            from app.services.protected_commissioning import monitor_cash

            try:
                obs = await monitor_cash(
                    db, b["scope"], b["desk"], b["native"], book, r, obs, m.now, save_terminal=True
                )
                if obs.get("partitionDigest") and obs["state"] == "FLAT":
                    await db.commit()
            except ValueError as exc:
                # An ambiguous ranked handoff blocks fresh ownership proof.
                # Preserve the incident, but do not relabel it a SPY stop failure.
                detail = {
                    "reason": str(exc) if str(exc).isupper() else "UNVERIFIED_PARTITION",
                    "checkedAt": m.now().isoformat(),
                    "state": "BLOCKED_ACCOUNT_PARTITION",
                }
                await m.event(db, ref, "PARTITION_BLOCKED:" + m.digest(detail), detail)
                await db.commit()
                print(json.dumps(detail), flush=True)
                return False
        obs["directLegs"] = [
            {k: v.get(k) for k in ("id", "status", "type", "limit_price", "stop_price", "qty")}
            for v in direct
        ]
        obs["entryFillPrice"] = (parent or {}).get("filled_avg_price")
        obs["positionQuantity"] = obs["owned"]
        p.check_identity(await r("/account"), b["native"])
        async with m.sessions.begin() as db:
            await m.event(db, ref, "READ:" + m.digest(obs), obs)
            if (
                obs["state"] == "PROTECTED"
                and obs["protectionBasis"] == "NATIVE_CONTINGENT_STOP"
                and "targetReprice" not in obs
            ):
                await m.event(
                    db,
                    ref,
                    "PROTECTION_ALARM_RESOLVED",
                    dict(
                        parent=obs["parent"],
                        children=obs["checkedChildren"],
                        basis=obs["protectionBasis"],
                    ),
                )
                await m.notice(
                    db,
                    ref,
                    b,
                    "CONTINGENT_VERIFIED",
                    "Exact SPY bracket legs corroborated; prior protection classification superseded. Entry halt retained.",
                )
            if obs["state"] == "FLAT" and obs["cashTied"]:
                await m.notice(
                    db,
                    ref,
                    b,
                    "FLAT",
                    "SPY terminal exit, fills, zero inventory and cash independently reconciled.",
                )
        if obs["state"] == "UNPROTECTED":
            await m.incident("UNPROTECTED_SPY_POSITION")
        print(json.dumps(obs | {"checkedAt": m.now().isoformat()}, default=str), flush=True)
        return obs["state"] == "FLAT" and obs["cashTied"]
    finally:
        await r.close()


async def main():
    while True:
        try:
            done = await observe()
            if done or "--once" in sys.argv:
                return
        except Exception as exc:
            if "--once" in sys.argv:
                raise
            reason = (
                str(exc)
                if isinstance(exc, ValueError) and str(exc).isupper() and len(str(exc)) < 64
                else type(exc).__name__
            )
            await m.incident(reason)
            print("Observation unavailable: " + reason, flush=True)
        await asyncio.sleep(20)


if __name__ == "__main__":
    asyncio.run(main())
