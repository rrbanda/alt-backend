"""Replay an immutable point-in-time daily input bundle; emit a content-addressed receipt."""

import argparse
import json
import os
from hashlib import sha256
from pathlib import Path

from pydantic import AwareDatetime

from app.research.alt_mom import Batch, OpeningBook, OpeningQuote, allocate, scan
from app.research.decisions import Frozen


class Opening(Frozen):
    at: AwareDatetime
    regimeConfirmed: bool
    book: OpeningBook
    quotes: tuple[OpeningQuote, ...]


def replay(path, directory, opening=None, *, portfolio=False, action_archive=None):
    raw = path.read_bytes()
    if portfolio:
        from app.research.momentum_portfolio import Study
        from app.research.momentum_portfolio import replay as replay_portfolio

        if opening:
            raise ValueError("Portfolio bundles already contain opening observations")
        study = Study.model_validate_json(raw)
        if action_archive:
            from datetime import datetime, time
            from app.research.alt_mom import ET
            from app.research.momentum_actions import events

            days = []
            for d in study.days:
                actions, affected = events(
                    action_archive,
                    d.actionsRef,
                    d.session,
                    datetime.combine(d.session, time(9, 30), ET),
                    {s.ticker: s.assetId for s in d.signal.securities},
                )
                if not set(d.actionAffectedAssets) <= set(affected):
                    raise ValueError("ACTION_COVERAGE_CONFLICT")
                declared = {e.id: e for e in d.actions}
                if not declared.keys() <= {e.id for e in actions}:
                    raise ValueError("UNBOUND_ACTION_EVIDENCE")
                normalized = []
                for e in actions:
                    if supplied := declared.get(e.id):
                        fields = {"confirmedStop", "confirmedTarget", "protectionRef"}
                        if supplied.model_dump(exclude=fields) != e.model_dump(exclude=fields):
                            raise ValueError("ACTION_TERMS_CONFLICT")
                        e = supplied
                    normalized.append(e)
                days.append(
                    d.model_copy(
                        update=dict(actions=tuple(normalized), actionAffectedAssets=affected)
                    )
                )
            study = study.model_copy(update=dict(days=tuple(days)))
        r = replay_portfolio(study)
    else:
        b = Batch.model_validate_json(raw)
        r = scan(b)
        r["kind"] = "DAILY_SELECTION_REPLAY"
    r["inputFileSha256"] = sha256(raw).hexdigest()
    if opening:
        raw_open = opening.read_bytes()
        inputs = Opening.model_validate_json(raw_open)
        r.update(
            openingFileSha256=sha256(raw_open).hexdigest(),
            opening=allocate(
                b, inputs.at, inputs.quotes, inputs.book, regime_confirmed=inputs.regimeConfirmed
            ),
        )
    blob = json.dumps(r, sort_keys=True, separators=(",", ":")).encode()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest = directory / (sha256(blob).hexdigest() + ".json")
    try:
        with os.fdopen(os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
            file.write(blob)
    except FileExistsError:
        if dest.read_bytes() != blob:
            raise ValueError("RECEIPT_CONFLICT")
    return dest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("output_dir", type=Path)
    parser.add_argument(
        "--opening", type=Path, help="Optional frozen T+1 quote and account observations"
    )
    parser.add_argument(
        "--portfolio", action="store_true", help="Replay the chronological shared portfolio"
    )
    parser.add_argument(
        "--persist-portfolio",
        action="store_true",
        help="Also retain modeled session ledgers in PostgreSQL",
    )
    parser.add_argument(
        "--action-archive",
        type=Path,
        help="Verify and translate the session's pinned Alpaca action pages",
    )
    args = parser.parse_args()
    if args.persist_portfolio and not args.portfolio:
        parser.error("--persist-portfolio requires --portfolio")
    if args.action_archive and not args.portfolio:
        parser.error("--action-archive requires --portfolio")
    receipt = replay(
        args.bundle,
        args.output_dir,
        args.opening,
        portfolio=args.portfolio,
        action_archive=args.action_archive,
    )
    if args.persist_portfolio:
        import asyncio
        from app.database import async_session_factory
        from app.services.momentum_replay_store import store

        async def persist():
            async with async_session_factory.begin() as db:
                await store(db, json.loads(receipt.read_bytes()))

        asyncio.run(persist())
    print(receipt)
