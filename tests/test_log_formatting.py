"""structlog must interpolate %-style arguments (worker logs lost every value before)."""
from __future__ import annotations

import structlog


def test_positional_arguments_are_rendered(capsys):
    structlog.reset_defaults()
    structlog.configure(
        processors=[
            structlog.stdlib.add_log_level,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.processors.KeyValueRenderer(key_order=["event"]),
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=False,
    )
    structlog.get_logger("t").info("tiers approved=%d doubtful=%d factor=%.2f", 3, 1, 0.75)
    out = capsys.readouterr().out
    assert "approved=3 doubtful=1 factor=0.75" in out and "%d" not in out
    structlog.reset_defaults()


def test_worker_and_api_configs_include_the_formatter():
    from pathlib import Path
    for f in ("app/orb_worker.py", "app/main.py"):
        assert "PositionalArgumentsFormatter()" in Path(f).read_text(), f
