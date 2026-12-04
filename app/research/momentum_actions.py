"""Translate captured Alpaca events only when the original vintage and listing identity are known."""  # noqa: E501

import json
import re
from datetime import date, datetime
from hashlib import sha256

from .momentum_portfolio import CorporateAction


def events(root, receipt, session, known_by, listing_ids):
    def load(ref):
        if not re.fullmatch("[0-9a-f]{64}", ref):
            raise ValueError("INVALID_ACTION_REFERENCE")
        raw = (root / "sources" / ref).read_bytes()
        if sha256(raw).hexdigest() != ref:
            raise ValueError("CORPORATE_ACTION_DIGEST_CHANGED")
        return json.loads(raw)

    index = load(receipt)
    at = datetime.fromisoformat(index["observedAt"])
    if at > known_by or not date.fromisoformat(index["session"]) <= session <= date.fromisoformat(
        index.get("through", index["session"])
    ):
        raise ValueError("ACTION_COVERAGE_OR_VINTAGE_UNKNOWN")
    seen = {}
    out = []
    affected = set()
    for ref in index["pages"]:
        for kind, rows in load(ref)["corporate_actions"].items():
            for r in rows:
                symbols = {v for k, v in r.items() if k == "symbol" or k.endswith("_symbol")}
                if not symbols:
                    raise ValueError("UNKNOWN_ACTION_LISTING")
                matches = {listing_ids[s] for s in symbols if s in listing_ids}
                if not matches:
                    continue
                if len(matches) != 1:
                    raise ValueError("MULTIPLE_ACTION_LISTINGS")
                asset = matches.pop()
                dt = r.get("ex_date") or r.get("effective_date") or r.get("process_date")
                if not dt:
                    raise ValueError("UNKNOWN_ACTION_EFFECTIVE_DATE")
                if date.fromisoformat(dt) != session:
                    continue
                affected.add(asset)
                identity = r["id"]
                if identity in seen:
                    if seen[identity] != r:
                        raise ValueError("CONFLICTING_ACTION_REVISION")
                    continue
                seen[identity] = r
                common = dict(id=identity, assetId=asset, exDate=session, sourceRef=ref, knownAt=at)
                if kind in {"forward_splits", "reverse_splits"}:
                    out.append(
                        CorporateAction(
                            **common, kind="SPLIT", oldRate=r["old_rate"], newRate=r["new_rate"]
                        )
                    )
                elif kind == "cash_dividends":
                    out.append(
                        CorporateAction(
                            **common,
                            kind="CASH_DIVIDEND",
                            cashPerShare=r["rate"],
                            payable=r["payable_date"],
                        )
                    )
                else:
                    raise ValueError("UNSUPPORTED_CORPORATE_ACTION")
    return tuple(out), tuple(sorted(affected))
