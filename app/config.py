"""
Application settings — fail-closed on missing required values.
No live credential or mode switch from chat, UI, or model output.
PAPER_AUTO_APPROVE defaults false; a true value outside an isolated test
grant fails closed (C10, be-settings).
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL


class TradingMode(StrEnum):
    PAPER = "PAPER"
    LIVE = "LIVE"


class BotMode(StrEnum):
    DISABLED = "DISABLED"
    PAPER = "PAPER"
    LIVE = "LIVE"


class Settings(BaseSettings):
    HOLDING_STALENESS_WARNING_DAYS: int = Field(default=30, ge=1, le=365)
    WEALTH_COMPARISON_TTL_MINUTES: int = Field(default=15, ge=1, le=60)
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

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
    NEXTAUTH_SECRET: str = Field(
        default="", repr=False
    )  # required for authenticated routes; liveness exempt
    DESK_ASSERTION_SECRET: str = Field(default="", repr=False)
    AGENT_API_KEY: str = Field(default="", repr=False)
    OWNER_SUBJECT: str = ""
    DESK_ISSUER: str = "alpharadar-desk"
    DESK_AUDIENCE: str = "alt-backend"

    # --- Operational mode (CONFIG.md) ---
    TRADING_MODE: TradingMode = TradingMode.PAPER
    BOT_MODE: BotMode = BotMode.DISABLED
    PAPER_AUTO_APPROVE: bool = False  # never true in live; test grant only (C10)

    # --- Deployment identity (required, fail-closed) ---
    INSTALLATION_ID: str = ""  # unique per deployment; gates are scoped by this
    ENVIRONMENT: Literal["paper", "live", "test"] = "paper"

    # --- Broker config (absence ⇒ unavailable; never infer mode from key text) ---
    ALPACA_KEY_ID: str = Field(default="", repr=False)
    ALPACA_SECRET_KEY: str = Field(default="", repr=False)
    ALPACA_BASE_URL: str = "https://paper-api.alpaca.markets"
    ALPACA_EXPECTED_ACCOUNT_NUMBER: str = ""
    # Dedicated operator-only paper conformance deployment. Zero disables submission.
    ALPACA_DATA_FEED: Literal["iex", "sip"] = "iex"
    PEAD_SCAN_ARCHIVE: str = ""  # operator-mounted point-in-time session exports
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

    # --- Interactive Brokers Gateway (future live trading path) ---
    IBKR_GATEWAY_HOST: str = "localhost"
    IBKR_GATEWAY_PORT_LIVE: int = 7497  # IB Gateway live port (TWS uses 7496)
    IBKR_GATEWAY_PORT_PAPER: int = 7498  # IB Gateway paper port (TWS paper uses 7497)
    IBKR_CLIENT_ID: int = 1  # Must be unique per simultaneous connection
    IBKR_ACCOUNT_ID: str = ""  # IB account number (DU... for paper, U... for live)

    # --- ALT-ORB-01 Paper authorization (§17) — env is the standing authorization source ---
    # Only deployment administrators can set these; no user API or strategy agent grants itself autho  # noqa: E501
    ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED: bool = (
        False  # true = owner-authorized simulated Paper writes
    )
    ALTOGUARDA_PAPER_ACCOUNT_ID: str = ""  # verified existing Alpaca Paper account ID
    ALTOGUARDA_PAPER_STRATEGY: str = ""  # active strategy version e.g. "ALT-ORB-01"
    ALTOGUARDA_PAPER_MAX_ALLOCATED_CAPITAL_USD: str = (
        "ACCOUNT_EQUITY"  # ceiling or "ACCOUNT_EQUITY"
    )
    ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD: str = (
        "500"  # realized + unrealized; breach blocks entries and flattens; "NONE" = unlimited
    )
    ALTOGUARDA_ORB_MAX_OPEN_POSITIONS: int = 20
    # Daily bars (ATR, ADV, prior close): free plan allows historical SIP when the query
    # ends >15 min ago; "iex" is the fallback. Intraday OR/RVOL data stays on the live feed.
    ALTOGUARDA_ORB_DAILY_BARS_FEED: Literal["sip", "iex"] = "sip"
    ALTOGUARDA_ALPACA_DATA_RPM: int = 180  # free plan limit is 200/min per API key
    # Full-universe RVOL selection (Zarattini/Barbon/Aziz 2024): rank every eligible stock by
    # 09:30-09:35 relative volume at 09:35 and trade the top 20 (RVOL >= 1) instead of the
    # 09:25 premarket-narrowed universe. Default OFF; the premarket universe stays the fallback.
    # See app/orb_full_universe.py and docs/full-universe-rvol.md.
    ALTOGUARDA_ORB_FULL_UNIVERSE_RVOL: bool = False
    # Thin-scan top-up: when the premarket-scan universe has fewer stocks than this, add
    # names from the ADV top-30 (same filters) so the 09:35 RVOL ranking has a real
    # cross-section. 0 disables.
    ALTOGUARDA_ORB_MIN_STOCK_UNIVERSE: int = 20
    ALTOGUARDA_ORB_FULL_UNIVERSE_SYMBOLS_PER_REQUEST: int = 100  # bars request symbol chunk
    ALTOGUARDA_ORB_FULL_UNIVERSE_CONCURRENCY: int = 4  # parallel bars requests at 09:35
    ALTOGUARDA_ORB_FULL_UNIVERSE_OR_TIMEOUT_SECONDS: float = 20.0  # 09:35 fetch+rank budget
    ALTOGUARDA_ORB_FULL_UNIVERSE_PREP_TIMEOUT_SECONDS: float = 900.0  # premarket prep budget
    ALTOGUARDA_ORB_FULL_UNIVERSE_MIN_COVERAGE: float = 0.5  # min share of eligible with OR bars
    ALTOGUARDA_ORB_FULL_UNIVERSE_MIN_IEX_OR_BASELINE: int = 200  # IEX shares, noise floor
    # Eligibility hard exclusions (alt-agi EligibilityAssessment, RULE_MANIFEST
    # eligibility_hard_exclusions): at the 09:25 universe freeze (and the 09:35 full-universe
    # selection) drop symbols alt-agi marked eligible=false for one of these reason codes.
    # Missing/stale/malformed/non-deterministic record → no exclusions. A newer record can
    # lift a HALTED exclusion (entry gate only; dropped names are not re-added).
    ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS: bool = True
    # Observability: the worker serves Prometheus metrics on this port (0 = off), and
    # critical events go to this webhook (Slack-compatible JSON; empty = off).
    ALTOGUARDA_ORB_METRICS_PORT: int = 9108
    ALTOGUARDA_ALERT_WEBHOOK_URL: str = ""
    # True: the broker account is used only by ALT-ORB-01, so leftover LONG shares in a
    # symbol it traded (with no open strategy position) are its own unprotected residue
    # and are sold. False (shared account): they are alerted, never sold. Shorts are always
    # covered — the strategy is long-only, so a short is always an error.
    ALTOGUARDA_ORB_ACCOUNT_DEDICATED: bool = True
    # Comma-separated alt-agi reason codes (alt_agi/pipeline/event_risk.py BLOCKING_REASONS ⊇
    # these). PRICE_BELOW_MIN is omitted: the worker's own $5 price floor already applies.
    ALTOGUARDA_ORB_ELIGIBILITY_HARD_REASONS: str = "HALTED,SPLIT_WITHIN_2_SESSIONS,ILLIQUID"
    ALTOGUARDA_PDT_MIN_EQUITY_USD: str = "25000"
    ALTOGUARDA_PAPER_MARKET_DATA_FEED: Literal["auto", "iex", "sip"] = "auto"
    ALTOGUARDA_PAPER_SMOKE_TEST_ENABLED: bool = False  # operational smoke test; default false
    ALTOGUARDA_LIVE_EXECUTION_ENABLED: bool = False  # must be true when TRADING_MODE=LIVE
    ALTOGUARDA_LIVE_AUTONOMOUS_APPROVED: bool = False  # owner authorization for live writes
    ALTOGUARDA_LIVE_ACCOUNT_ID: str = ""  # verified live Alpaca account ID

    # --- alt-agi intelligence consumer configuration ---
    ALT_AGI_API_URL: str = ""  # e.g. http://alt-agi:8090; empty = disabled
    ALT_AGI_API_TOKEN: str = ""  # bearer token for alt-agi API
    ALT_AGI_PREMARKET_SCAN_ENABLED: bool = True  # fetch PREMARKET_SCAN for catalyst-first universe
    ALT_AGI_CONSUMER_MODE: str = "disabled"  # "disabled", "shadow", or "active_paper"
    ALT_AGI_REQUEST_TIMEOUT_SECONDS: float = 5.0
    ALT_AGI_CACHE_MAX_SECONDS: int = 300
    ALT_AGI_GATE_THRESHOLD: float = (
        0.5  # approved iff contextual_rank/n <= threshold; <=0 or >=1 = all approved
    )
    # The 'doubtful' tier is sized x0.5 in active_paper (an active alt-agi lever).
    # False bypasses it, like listing doubtful_sizing in ALT_AGI_LEVERS_DISABLED.
    ALT_AGI_DOUBTFUL_SIZING_ENABLED: bool = True
    # AI lever kill switch: False bypasses every alt-agi lever (doubtful_sizing,
    # regime_sizing, predicted_return_scaling, model_haircut, eligibility_exclusion,
    # catalyst_veto).
    # Rule levers (SPY<SMA200, VIX stress) are unaffected. Read at session start.
    ALT_AGI_LEVERS_ENABLED: bool = True
    # Comma-separated alt-agi lever ids to bypass individually (read at session start).
    ALT_AGI_LEVERS_DISABLED: str = ""
    # catalyst_veto lever: poll alt-agi /v1/market-data/catalyst-vetoes for the remaining
    # candidates every N seconds after the freeze while entries are open (skip-only).
    ALT_AGI_CATALYST_VETO_POLL_SECONDS: float = 60.0
    ALT_AGI_CATALYST_VETO_TIMEOUT_SECONDS: float = 20.0

    # --- CONFIG.md parameters (exact fractions, do not alter units) ---
    AUTOPILOT_DRIFT_THRESHOLD_PCT: Decimal = Decimal("5.0")  # percentage points, not fraction

    @field_validator(
        "ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED",
        "ALTOGUARDA_PAPER_SMOKE_TEST_ENABLED",
        "ALTOGUARDA_LIVE_EXECUTION_ENABLED",
        "ALTOGUARDA_LIVE_AUTONOMOUS_APPROVED",
        mode="before",
    )
    @classmethod
    def validate_orb_bool(cls, v: object) -> bool:
        if isinstance(v, str):
            return v.strip().lower() == "true"  # exact "true" only per §17
        return bool(v)

    @field_validator("ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD", mode="after")
    @classmethod
    def validate_daily_loss(cls, v: str) -> str:
        # A typo here used to disable the loss limit silently. Refuse to start instead.
        if v.strip().upper() == "NONE":
            return "NONE"
        try:
            amount = Decimal(v.strip())
        except Exception as exc:
            raise ValueError(
                f"ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD={v!r} is not a number or NONE"
            ) from exc
        if not amount.is_finite() or amount <= 0:
            raise ValueError(f"ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD={v!r} must be > 0 or NONE")
        return str(amount)

    @field_validator("PAPER_AUTO_APPROVE", mode="before")
    @classmethod
    def validate_paper_auto_approve(cls, v: object) -> bool:
        if isinstance(v, str):
            return v.lower() in ("1", "true", "yes")
        return bool(v)

    @model_validator(mode="after")
    def validate_live_constraints(self) -> Settings:
        if not self.DATABASE_URL:
            self.DATABASE_URL = URL.create(
                "postgresql+asyncpg",
                username=self.POSTGRES_USER,
                password=self.POSTGRES_PASSWORD or None,
                host=self.POSTGRES_HOST,
                port=self.POSTGRES_PORT,
                database=self.POSTGRES_DB,
            ).render_as_string(hide_password=False)
        if self.TRADING_MODE == TradingMode.LIVE and self.PAPER_AUTO_APPROVE:
            raise ValueError("PAPER_AUTO_APPROVE must be false in LIVE mode (C10)")
        if self.BOT_MODE == BotMode.LIVE and self.TRADING_MODE != TradingMode.LIVE:
            raise ValueError("BOT_MODE=LIVE requires TRADING_MODE=LIVE")
        if self.TRADING_MODE == TradingMode.LIVE and not self.ALTOGUARDA_LIVE_EXECUTION_ENABLED:
            raise ValueError(
                "TRADING_MODE=LIVE requires ALTOGUARDA_LIVE_EXECUTION_ENABLED=true — "
                "set both explicitly to authorize live trading"
            )
        if self.ALTOGUARDA_LIVE_EXECUTION_ENABLED and self.TRADING_MODE != TradingMode.LIVE:
            raise ValueError(
                "ALTOGUARDA_LIVE_EXECUTION_ENABLED=true requires TRADING_MODE=LIVE"
            )
        if self.ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED and not self.INSTALLATION_ID:
            raise ValueError(
                "INSTALLATION_ID must be set when ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED=true — "
                "empty INSTALLATION_ID causes session ID collisions between deployments"
            )
        return self

    @property
    def gate_scope(self) -> str:
        """Canonical scope key for the trading gate row (C7 — not a singleton)."""
        return f"{self.ENVIRONMENT}:{self.INSTALLATION_ID}"

    def broker_available(self) -> bool:
        """True only when the correct key pair is configured for the active mode.
        Never infers mode from key text (be-settings).
        """
        if not (self.ALPACA_KEY_ID and self.ALPACA_SECRET_KEY):
            return False
        if self.TRADING_MODE == TradingMode.LIVE:
            return bool(self.ALTOGUARDA_LIVE_EXECUTION_ENABLED and self.ALTOGUARDA_LIVE_ACCOUNT_ID)
        return True  # PAPER


settings = Settings()
