"""AR-002: broker balances for one independently signed Alpaca Paper share only."""

from decimal import Decimal as D
from decimal import localcontext

from app.brokers import alpaca_paper as paper

POLICY = "ONE_SHARE_ALPACA_BALANCES_V1"
DAY_POLICY = "DAY_ALPACA_BALANCES_V1"


def check_concentration(account, positions):
    """Paper position weights have no threshold; still require valid valuations."""
    from app.config import settings
    from app.services.ticket_service import deny

    if settings.TRADING_MODE != "PAPER" or settings.ENVIRONMENT not in {"paper", "test"}:
        deny("PAPER_DEPLOYMENT_REQUIRED", 403)

    with localcontext() as ctx:
        ctx.prec = 90
        equity = D(paper.amount(account.get("equity")))
        if equity <= 0:
            deny("INVALID_ACCOUNT_EQUITY")
        for position in positions:
            paper.amount(position.get("market_value"), signed=True)


def capacity(account, reserve):
    with localcontext() as ctx:
        ctx.prec = 90
        if (
            account.get("status") != "ACTIVE"
            or account.get("currency") != "USD"
            or any(
                account.get(k) is not False
                for k in ("trading_blocked", "account_blocked", "trade_suspended_by_user")
            )
        ):
            raise ValueError("Account unavailable")
        cash, bp, hold = (
            D(paper.amount(n)) for n in (account.get("cash"), account.get("buying_power"), reserve)
        )
        return min(cash, bp) - hold


async def snapshot(acct, mandate, risk):
    from app.services.ticket_service import _decimal, deny

    account = await paper.read("/account")
    paper.check_identity(account, acct.broker_account_ref)
    check_concentration(account, await paper.read("/positions", shape=list))
    reserve = (mandate.desk_terms or {}).get("cashReserveUsd")
    available = capacity(account, reserve)
    with localcontext() as ctx:
        ctx.prec = 90
        if (
            D(paper.amount(account.get("equity"))) != risk.equity_usd
            or D(account["cash"]) + risk.gross_exposure_usd != risk.equity_usd
        ):
            deny("BROKER_BALANCE_BOOK_MISMATCH")
    return dict(
        basis=POLICY,
        settlement="UNKNOWN",
        cashUsd=_decimal(D(account["cash"])),
        buyingPowerUsd=_decimal(D(account["buying_power"])),
        reserveUsd=_decimal(D(reserve)),
    ), available
