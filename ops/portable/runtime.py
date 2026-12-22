"""Container entrypoint (roles: api, orb-worker). No engine socket or host-session APIs."""

import os
import sys
from pathlib import Path


def configure(role):
    if os.getenv("ENVIRONMENT") != "paper" or os.getenv("TRADING_MODE") != "PAPER":
        raise ValueError("PAPER_ONLY")
    # Compose file secrets, not CLI or container-inspect credential values.
    # Each entry is (env_var, [candidate_secret_filenames...]).
    # Tries each filename in order; first found wins.
    # Short names are for file-based SECRET_DIR deployments.
    # Long names (alpharadar-basic-observe-*) are for registered-secret deployments.
    for key, candidates in (
        ("POSTGRES_PASSWORD", ["db_login", "db_admin",
                               "alpharadar-basic-observe-postgres-password"]),
        ("ALPACA_KEY_ID",     ["broker_key",
                               "alpharadar-basic-observe-alpaca-key-id"]),
        ("ALPACA_SECRET_KEY", ["broker_secret",
                               "alpharadar-basic-observe-alpaca-secret-key"]),
        ("ALPACA_EXPECTED_ACCOUNT_NUMBER", ["broker_number",
                               "alpharadar-basic-observe-alpaca-expected-account-number"]),
        # Application tokens (env still wins when set, as for every entry above).
        ("ALT_AGI_API_TOKEN", ["alt_agi_token"]),
        ("AGENT_API_KEY",     ["agent_api_key"]),
        ("DESK_ASSERTION_SECRET", ["desk_assertion_secret"]),
    ):
        # Security check: broker creds must only be in allowed roles
        is_alpaca = key.startswith("ALPACA_")
        already_set = bool(os.getenv(key))
        any_file = any((Path("/run/secrets") / f).is_file() for f in candidates)
        if (
            is_alpaca
            and role not in ("orb-worker", "api", "allocator")
            and (any_file or already_set)
        ):
            raise ValueError("BROKER_SECRET_OUTSIDE_BOUNDARY")
        # Find the first available secret file
        if not already_set:
            for fname in candidates:
                p = Path("/run/secrets") / fname
                if p.is_file():
                    v = p.read_text().strip()
                    if not v:
                        raise ValueError(f"EMPTY_SECRET: {fname}")
                    os.environ[key] = v
                    break


if __name__ == "__main__":
    role = sys.argv[1]
    sys.path.insert(0, "/app")
    configure(role)
    if role == "api":
        os.execv(sys.executable, [sys.executable, "-B", "-m", "app"])
    elif role == "allocator":
        # Monthly ETF allocator (D2); shares the paper account, never touches ORB symbols.
        from app.allocator.runner import run as allocator_run

        allocator_run()
    elif role == "orb-worker":
        # run() installs the SIGTERM handler: a bare asyncio.run() let SIGTERM kill the
        # worker mid-session with no task cancellation or connection cleanup.
        from app.orb_worker import run as orb_run

        orb_run()
    else:
        raise SystemExit("UNKNOWN_SERVICE_ROLE")
