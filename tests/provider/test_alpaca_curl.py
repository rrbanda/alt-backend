"""Opt-in E04 READ evidence. Only provider GETs; no direct application table setup."""

import asyncio
import json
import os
import secrets
import socket
import sys
import time

import pytest
from jose import jwt


@pytest.mark.skipif(
    os.getenv("ALPACA_READ_PROBE") != "1", reason="requires private Alpaca Paper credentials"
)
async def test_alpaca_paper_curl(engine):
    secret = secrets.token_urlsafe(48)
    env = {
        **os.environ,
        "DATABASE_URL": engine.url.render_as_string(hide_password=False),
        "TRADING_MODE": "PAPER",
        "ENVIRONMENT": "paper",
        "BOT_MODE": "DISABLED",
        "OWNER_SUBJECT": "probe",
        "INSTALLATION_ID": "provider-probe",
        "DESK_ASSERTION_SECRET": secret,
        "DESK_ISSUER": "probe",
        "DESK_AUDIENCE": "desk",
        "ALPACA_BASE_URL": "https://paper-api.alpaca.markets",
        "ALPACA_DATA_FEED": "iex",
    }
    now = int(time.time())
    token = jwt.encode(
        dict(
            sub="probe",
            scope="paper:provider-probe",
            mode="PAPER",
            iat=now,
            exp=now + 295,
            iss="probe",
            aud="desk",
        ),
        secret,
        algorithm="HS256",
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}/api/v1"
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--fd",
            str(sock.fileno()),
            "--no-access-log",
            "--log-level",
            "critical",
            pass_fds=(sock.fileno(),),
            env=env,
        )

        async def curl(label, path, body=None, status=200):
            args = [
                "curl",
                "--disable",
                "-sS",
                "--max-time",
                "55",
                "--noproxy",
                "*",
                "--config",
                "-",
                "-w",
                "\n%{http_code}",
                base + path,
            ]
            if body is not None:
                args += ["--json", json.dumps(body), "-H", "Idempotency-Key: " + label]
            child = await asyncio.create_subprocess_exec(*args, stdin=-1, stdout=-1)
            stdout, _ = await child.communicate(
                f'header = "Authorization: Bearer {token}"\n'.encode()
            )
            data, code = stdout.rsplit(b"\n", 1)
            print(label, code.decode(), flush=True)
            if int(code) != status:
                pytest.fail(
                    f"{label}: HTTP {code.decode()} ({json.loads(data).get('error', 'unexpected')})"
                )
            return json.loads(data)

        try:
            async with asyncio.timeout(20):
                while True:
                    try:
                        _, w = await asyncio.open_connection("127.0.0.1", sock.getsockname()[1])
                        w.close()
                        await w.wait_closed()
                        break
                    except OSError:
                        await asyncio.sleep(0.05)
            a = await curl(
                "enroll",
                "/accounts",
                dict(alias="Paper", accountType="TAXABLE", provider="ALPACA", method="BROKER_READ"),
                201,
            )
            assert a["connectionState"] == "CONNECTED"
            account = a["accountId"]
            for name, path in [
                ("orders", "/orders?accountId=" + account),
                ("positions", "/positions?accountId=" + account),
                ("broker-observations", f"/accounts/{account}/broker-observations"),
                ("history", f"/accounts/{account}/history"),
                ("clock", "/market/clock"),
                ("calendar", "/market/calendar"),
                ("quote", "/market/quotes?instrumentId=SPY"),
                ("bars", "/market/instruments/SPY/bars"),
                ("news", "/market/news?instrumentId=SPY"),
            ]:
                await curl(name, path)
            accepted = await curl("sync", f"/accounts/{account}/sync", {}, 202)
            async with asyncio.timeout(60):
                while True:
                    receipt = await curl("receipt", accepted["receiptUrl"].removeprefix("/api/v1"))
                    if receipt["status"] != "PENDING":
                        break
                    await asyncio.sleep(0.5)
            if receipt["status"] != "UNRESOLVED" or not receipt["coveredFacts"]:
                pytest.fail("No persisted partial paper observation receipt")
        finally:
            proc.terminate()
            await proc.wait()
