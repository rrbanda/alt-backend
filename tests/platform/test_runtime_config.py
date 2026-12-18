import pytest
from pydantic import ValidationError
from sqlalchemy.engine import make_url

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


@pytest.mark.parametrize("key,value", [("API_PORT", "65536"), ("ALPACA_FILL_PAGE_SIZE", "101"),
                                       ("ALPACA_READ_TIMEOUT_SECONDS", "0")])
def test_invalid_runtime_setting_fails_at_startup(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
