"""AR-004: check a trusted Podman inspection inventory against a reviewed key roster.

One necessary promotion check, not a grant or a substitute for broker
revocation. Inputs are sanitized by the trusted deployment operator. Unknown
sources, environment injections or uninspected hosts must block the inventory
collection rather than be treated as empty. Do not pass credential values.
"""

import re


def verify_placement(rows, *, successor_image, successor_id, new_refs, old_refs, phase):
    if phase not in {"read-recovery", "armed"}:
        raise ValueError("UNKNOWN_HANDOFF_PHASE")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", successor_image) or not re.fullmatch(
        r"[a-f0-9]{64}", successor_id
    ):
        raise ValueError("EXACT_SUCCESSOR_REQUIRED")
    if len(new_refs) != 2 or len(old_refs) != 2 or new_refs & old_refs:
        raise ValueError("DISTINCT_SECRET_GENERATIONS_REQUIRED")
    owners = []
    ids = set()
    for row in rows:
        ident = row["containerId"]
        if ident in ids or not re.fullmatch(r"[a-f0-9]{64}", ident):
            raise ValueError("AMBIGUOUS_RUNTIME_INVENTORY")
        ids.add(ident)
        refs = set(row["secretIds"])
        if refs & old_refs and (row["running"] or row["restartable"]):
            raise ValueError("RETIRED_KEY_STILL_MOUNTED")
        if refs & new_refs:
            # A dormant mount also exposes the new secret to a future start.
            if (
                ident != successor_id
                or row["image"] != successor_image
                or not new_refs <= refs
                or row["service"] != "executor"
                or phase != "armed"
            ):
                raise ValueError("UNAUTHORIZED_REPLACEMENT_KEY_RECIPIENT")
            if not row["running"]:
                raise ValueError("SUCCESSOR_NOT_RUNNING")
            owners.append(ident)
    if len(owners) != (1 if phase == "armed" else 0):
        raise ValueError("WRITER_KEY_DISTRIBUTION_INCOMPLETE")
    return len(owners)
