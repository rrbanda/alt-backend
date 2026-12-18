"""AR-000 / ENTRY-1: real curl against a real uvicorn process, validated against the vendored contract.

The contract (contracts/openapi.yaml) now covers only the surviving desk surface: public liveness
and the market reads. With no qualified Alpaca Paper credentials every market read must fail
closed with a contract-shaped ApiError, never a fabricated observation.
"""
import asyncio
import json
import os
import secrets
import shutil
import socket
import sys
import time
from hashlib import sha256
from pathlib import Path

import pytest
import yaml
from jose import jwt
from jsonschema import Draft202012Validator, FormatChecker

CONTRACT_PATHS = {
    "/health", "/market/clock", "/market/calendar", "/market/quotes",
    "/market/instruments/{id}/bars", "/market/regime", "/market/corporate-actions", "/market/news",
}


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("curl") is None, reason="curl not installed")
async def test_curl_desk():
    raw = Path("contracts/openapi.yaml").read_bytes()
    assert sha256(raw).hexdigest() == "5bad51e67a01b022f879f669c13e2fb5efd68a6e5861772f8e140c54345cf38e"
    spec = yaml.safe_load(raw)
    assert set(spec["paths"]) == CONTRACT_PATHS
    secret = secrets.token_urlsafe(40)
    env = {k: v for k, v in os.environ.items() if not k.startswith("ALPACA_")}
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "uvicorn", "app.main:app",
            "--fd", str(sock.fileno()), "--log-level", "error", pass_fds=(sock.fileno(),), env={
                **env, "DATABASE_URL": "postgresql+asyncpg://unused:unused@127.0.0.1:1/unused",
                "ENVIRONMENT": "test", "TRADING_MODE": "PAPER", "BOT_MODE": "DISABLED",
                "OWNER_SUBJECT": "desk-test", "DESK_ASSERTION_SECRET": secret,
                "INSTALLATION_ID": "curl", "DESK_ISSUER": "fixture", "DESK_AUDIENCE": "fixture",
                "ALPACA_KEY_ID": "", "ALPACA_SECRET_KEY": "", "ALPACA_EXPECTED_ACCOUNT_NUMBER": "",
                })
        now = int(time.time())
        token = jwt.encode(dict(sub="desk-test", scope="test:curl", mode="PAPER", iss="fixture",
                                aud="fixture", iat=now, exp=now+180), secret, algorithm="HS256")

        async def curl(path, schema, status=200, auth=True):
            args = ["curl", "--disable", "--silent", "--show-error", "--noproxy", "*", "--max-time", "8",
                    "--config", "-", "-w", "\n%{http_code}", f"http://127.0.0.1:{port}/api/v1{path}"]
            sub = await asyncio.create_subprocess_exec(*args, stdin=-1, stdout=-1)
            config = f'header = "Authorization: Bearer {token}"\n' if auth else ""
            stdout, _ = await sub.communicate(config.encode())
            payload, code = stdout.rsplit(b"\n", 1)
            assert int(code) == status, payload
            result = json.loads(payload)
            Draft202012Validator({"components": spec["components"],
                                  "$ref": "#/components/schemas/" + schema},
                                 format_checker=FormatChecker()).validate(result)
            return result
        try:
            async with asyncio.timeout(10):
                while True:
                    try:
                        _, w = await asyncio.open_connection("127.0.0.1", port)
                        w.close()
                        await w.wait_closed()
                        break
                    except OSError:
                        await asyncio.sleep(.03)
            assert await curl("/health", "Liveness", auth=False) == {"status": "UP"}
            await curl("/market/clock", "ApiError", 401, auth=False)
            for path in ("/market/clock", "/market/calendar", "/market/quotes?instrumentId=AAPL",
                         "/market/instruments/AAPL/bars", "/market/regime",
                         "/market/corporate-actions", "/market/news"):
                await curl(path, "ApiError", 503)
            # Removed desk routes are gone, not merely unauthorized.
            for path in ("/accounts", "/household", "/strategies", "/capabilities", "/orders"):
                await curl(path, "ApiError", 404)
        finally:
            proc.terminate()
            await proc.wait()
