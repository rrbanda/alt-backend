"""Smoke test: intelligence-export router is importable and capabilities endpoint defined."""
from app.routers.intelligence_export import _snap_id, router


def test_snap_id_deterministic():
    a = _snap_id("SESSION", "session-123", "2026-01-15")
    b = _snap_id("SESSION", "session-123", "2026-01-15")
    assert a == b
    assert len(a) == 64  # full SHA-256 hex (corrected from truncated 32-char version)


def test_snap_id_different_inputs():
    a = _snap_id("SESSION", "session-123", "2026-01-15")
    b = _snap_id("CANDIDATES", "session-123", "2026-01-15")
    assert a != b


def test_router_has_expected_paths():
    paths = {r.path for r in router.routes}
    assert "/api/v1/intelligence-export/capabilities" in paths
    assert "/api/v1/intelligence-export/sessions/current" in paths
    assert "/api/v1/intelligence-export/snapshots" in paths
    assert "/api/v1/intelligence-export/snapshots/{snapshot_id}" in paths
