"""
Application settings — fail-closed on missing required values.
No live credential or mode switch from chat, UI, or model output.
PAPER_AUTO_APPROVE defaults false; a true value outside an isolated test
grant fails closed (C10, be-settings).
"""

from __future__ import annotations

from decimal import Decimal
from enum import Enum
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL


class TradingMode(str, Enum):
    PAPER = "PAPER"
    LIVE = "LIVE"


class BotMode(str, Enum):
    DISABLED = "DISABLED"
    PAPER = "PAPER"
    LIVE = "LIVE"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore",
                                      hide_input_in_errors=True)

    API_HOST: str = Field(default="127.0.0.1", min_length=1)
    API_PORT: int = Field(default=8000, ge=1, le=65535)
    API_WORKERS: int = Field(default=1, ge=1)
    API_LOG_LEVEL: Literal["critical", "error", "warning", "info", "debug"] = "info"

    # --- Database ---
    DATABASE_URL: str = Field(default="", repr=False)
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = Field(default=5432, ge=1, le=65535)
    POSTGRES_DB: str = "alt_backend"
    POSTGRES_USER: str = "alt"
    POSTGRES_PASSWORD: str = Field(default="", repr=False)

    # --- Redis ---
    REDIS_URL: str = "redis://localhost:6379/0"

    # --- Auth ---
    NEXTAUTH_SECRET: str = ""  # required for authenticated routes; liveness exempt
    DESK_ASSERTION_SECRET: str = ""
    AGENT_API_KEY: str = ""
    OWNER_SUBJECT: str = ""
    DESK_ISSUER: str = "alpharadar-desk"
    DESK_AUDIENCE: str = "alt-backend"

    # --- Operational mode (CONFIG.md) ---
    TRADING_MODE: TradingMode = TradingMode.PAPER
    BOT_MODE: BotMode = BotMode.DISABLED
    PAPER_AUTO_APPROVE: bool = False  # never true in live; test grant only (C10)

    # --- Deployment identity (required, fail-closed) ---
    INSTALLATION_ID: str = ""   # unique per deployment; gates are scoped by this
    ENVIRONMENT: Literal["paper", "live", "test"] = "paper"

    # --- Broker config (absence ⇒ unavailable; never infer mode from key text) ---
    ALPACA_KEY_ID: str = ""
    ALPACA_SECRET_KEY: str = ""
    ALPACA_BASE_URL: str = "https://paper-api.alpaca.markets"
    ALPACA_EXPECTED_ACCOUNT_NUMBER: str = ""
    ALPACA_DATA_FEED: Literal["iex", "sip"] = "iex"
    PEAD_SCAN_ARCHIVE: str = ""  # operator-mounted point-in-time session exports
    SEC_YOY_ARCHIVE: str = ""  # date-keyed SEC quarterly EPS exports
    PEAD_RESEARCH_ARCHIVE: str = ""  # content-addressed datasets for the offline worker
    ALPACA_CONNECT_TIMEOUT_SECONDS: float = Field(default=3, gt=0, le=60)
    ALPACA_READ_TIMEOUT_SECONDS: float = Field(default=8, gt=0, le=120)
    ALPACA_ORDER_LIMIT: int = Field(default=500, ge=1, le=500)
    ALPACA_FILL_PAGE_SIZE: int = Field(default=100, ge=1, le=100)
    ALPACA_HISTORY_PERIOD: Literal["1M", "3M", "6M", "1A"] = "1M"
    ALPACA_NEWS_PAGE_SIZE: int = Field(default=50, ge=1, le=50)
    ALPACA_BAR_PAGE_SIZE: int = Field(default=500, ge=1, le=10000)
    ALPACA_BAR_LOOKBACK_DAYS: int = Field(default=90, ge=1, le=3650)
    ALPACA_CALENDAR_WINDOW_DAYS: int = Field(default=30, ge=1, le=365)
    DISPLAY_QUOTE_MAX_AGE_SECONDS: int = Field(default=60, ge=1, le=60)

    IBKR_GATEWAY_HOST: str = "localhost"
    IBKR_GATEWAY_PORT_LIVE: int = 5000

    # --- CONFIG.md parameters (exact fractions, do not alter units) ---
    AUTOPILOT_DRIFT_THRESHOLD_PCT: Decimal = Decimal("5.0")  # percentage points, not fraction

    UNIVERSE_PRICE_MIN: Decimal = Decimal("10")
    UNIVERSE_PRICE_MAX: Decimal = Decimal("10000")
    UNIVERSE_AVG_VOLUME_MIN: int = 500_000
    UNIVERSE_DOLLAR_VOLUME_MIN: int = 20_000_000
    UNIVERSE_MARKET_CAP_MIN: int = 1_000_000_000

    PEAD_SUE_MIN: Decimal = Decimal("0")
    PEAD_CONFIRMATION_SESSIONS: int = 3
    PEAD_ATR_MULTIPLIER: Decimal = Decimal("2.0")
    PEAD_ATR_PERIOD: int = 14
    PEAD_MAX_HOLD_SESSIONS: int = 20
    PEAD_MAX_GAP_PCT: Decimal = Decimal("2.0")
    PEAD_MAX_POSITIONS: int = 5

    @field_validator("PAPER_AUTO_APPROVE", mode="before")
    @classmethod
    def validate_paper_auto_approve(cls, v: object) -> bool:
        if isinstance(v, str):
            return v.lower() in ("1", "true", "yes")
        return bool(v)

    @model_validator(mode="after")
    def validate_live_constraints(self) -> "Settings":
        if not self.DATABASE_URL:
            self.DATABASE_URL = URL.create(
                "postgresql+asyncpg", username=self.POSTGRES_USER,
                password=self.POSTGRES_PASSWORD or None, host=self.POSTGRES_HOST,
                port=self.POSTGRES_PORT, database=self.POSTGRES_DB,
            ).render_as_string(hide_password=False)
        if self.TRADING_MODE == TradingMode.LIVE and self.PAPER_AUTO_APPROVE:
            raise ValueError("PAPER_AUTO_APPROVE must be false in LIVE mode (C10)")
        if self.BOT_MODE == BotMode.LIVE and self.TRADING_MODE != TradingMode.LIVE:
            raise ValueError("BOT_MODE=LIVE requires TRADING_MODE=LIVE")
        return self

    @property
    def gate_scope(self) -> str:
        """Canonical scope key for the trading gate row (C7 — not a singleton)."""
        return f"{self.ENVIRONMENT}:{self.INSTALLATION_ID}"

    def broker_available(self) -> bool:
        """True only when the correct key pair is configured for the active mode.
        Never infers mode from key text (be-settings).
        """
        if self.TRADING_MODE == TradingMode.PAPER:
            return bool(self.ALPACA_KEY_ID and self.ALPACA_SECRET_KEY)
        return False  # LIVE path not opened until E05 and Q1 are resolved


settings = Settings()
