"""Existing-account procedure identity; equity_candidate owns all release decisions."""

from datetime import datetime

EXECUTION = "ALT_MOM_EXISTING_RANKED_BRACKET_EXECUTION_V1"
STANDING = "ALT_MOM_STANDING_RANKED_BRACKET_V1"
VALIDATION = "OWNER_ONCE_PAPER_BRACKET_VALIDATION_V1"
BRACKETS = frozenset({EXECUTION, "NATIVE_BRACKET_V1", STANDING, VALIDATION})


def reference(scope: str, desk: str, native: str, now: datetime) -> str | None:
    try:
        from app.services.equity_candidate import active_reference
    except ImportError:
        return None
    ref = active_reference(scope, desk, native, now)
    if not isinstance(ref, str) or len(ref) != 64 or any(c not in "0123456789abcdef" for c in ref):
        return None
    return ref
