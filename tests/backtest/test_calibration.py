"""backtest/calibration.py: the entry-slippage summary written to alt-data."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal as D

from backtest.calibration import ADOPT_MIN_N, Fill, summarize


def _fill(day: int, digest: str, fill: str, trigger: str = "100", entry: str = "100",
          stop: str = "99") -> Fill:
    return Fill(date(2026, 12, day), digest, D(fill), D(trigger), D(entry), D(stop))


def test_slippage_in_bps_and_r() -> None:
    f = _fill(7, "aaaa", "100.50")
    assert round(f.bps, 6) == 50.0          # paid 0.50 above a 100 trigger
    assert f.r == 0.5                        # 0.50 over 1.00 planned risk per share
    assert _fill(7, "aaaa", "100.5", stop="100").r is None   # no planned risk → no R


def test_record_matches_the_alt_data_schema_shape() -> None:
    rec = summarize([_fill(7, "aaaa", "100.50"), _fill(8, "aaaa", "99.90")], date(2026, 12, 19))
    assert rec is not None
    assert re.fullmatch(r"C-[0-9]{4}-[0-9]{2}-[0-9]{2}-[a-z0-9-]+", rec["id"])
    for key in ("id", "measures", "window", "sample", "values", "source_query", "status"):
        assert key in rec
    assert rec["status"] == "provisional" and rec["measures"] == "entry_slippage"
    assert rec["window"] == {"start": "2026-12-07", "end": "2026-12-08"}
    assert rec["values"]["all"]["n"] == 2 and rec["values"]["all"]["mean_bps"] == 20.0


def test_segments_are_per_config_digest_in_time_order_and_flag_adoptable() -> None:
    fills = [_fill(17, "newer", "99.9")] + [_fill(7, "older", "100.2")] * ADOPT_MIN_N
    rec = summarize(fills, date(2026, 12, 19))
    assert rec is not None
    names = [s["name"] for s in rec["segments"]]
    assert names == ["config_digest older", "config_digest newer"]
    assert [s["adoptable"] for s in rec["segments"]] == [True, False]


def test_no_fills_writes_nothing() -> None:
    assert summarize([], date(2026, 12, 19)) is None
