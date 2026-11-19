from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy.engine import make_url

from app.brokers import alpaca_paper
from app.config import Settings


def test_settings_precedence_and_database_credentials(tmp_path, monkeypatch):
    dotenv = tmp_path / ".env"
    dotenv.write_text("API_PORT=8101\nPOSTGRES_HOST=localdb\nPOSTGRES_PASSWORD='p@ss:/%23'\n")
    for key in ("DATABASE_URL", "POSTGRES_HOST", "POSTGRES_PASSWORD", "API_PORT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("API_PORT", "8102")
    config = Settings(_env_file=dotenv)
    assert config.API_PORT == 8102
    db = make_url(config.DATABASE_URL)
    assert db.host == "localdb" and db.password == "p@ss:/%23"
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://reader@external/example")
    assert make_url(Settings(_env_file=dotenv).DATABASE_URL).host == "external"


async def test_fill_page_limit_applies_to_request_and_cursor(monkeypatch):
    monkeypatch.setenv("ALPACA_FILL_PAGE_SIZE", "1")
    monkeypatch.setenv("ALPACA_EXPECTED_ACCOUNT_NUMBER", "test-fixture")
    monkeypatch.setattr(alpaca_paper, "settings", Settings(_env_file=None))
    from app.models.account import Account
    ref = "ae34b494-6aa4-467d-8fde-eeebd71ce98a"
    account = Account(id="local", provider="ALPACA", method="BROKER_READ", broker_account_ref=ref)
    read = AsyncMock(side_effect=[
        dict(id=ref, account_number="test-fixture", currency="USD", equity="5", cash="5",
             buying_power="5", trading_blocked=False), [],
        [dict(id="activity", order_id="order", symbol="EX", side="buy", qty="1", price="1",
              transaction_time="2026-01-02T10:00:00Z")],
    ])
    monkeypatch.setattr(alpaca_paper, "read", read)
    assert (await alpaca_paper.observations(account))["nextFillCursor"] == "activity"
    read.assert_awaited_with("/account/activities/FILL", {"page_size": 1, "direction": "desc"}, shape=list)


@pytest.mark.parametrize("key,value", [("API_PORT", "65536"), ("ALPACA_FILL_PAGE_SIZE", "101"),
                                       ("ALPACA_READ_TIMEOUT_SECONDS", "0")])
def test_invalid_runtime_setting_fails_at_startup(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
