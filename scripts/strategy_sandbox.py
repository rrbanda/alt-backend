#!/usr/bin/env python3
"""Sandbox entrypoint (see ``backtest/strategy_sim/sandbox.py``). Run with ``python -IB``."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backtest.strategy_sim.sandbox import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
