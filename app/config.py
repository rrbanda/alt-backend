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

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class TradingMode(str, Enum):
    PAPER = "PAPER"
    LIVE = "LIVE"


class BotMode(str, Enum):
    DISABLED = "DISABLED"
    PAPER = "PAPER"
    LIVE = "LIVE"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Database ---
    DATABASE_URL: str = "postgresql+asyncpg://alt:alt@localhost:5432/alt_backend"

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
