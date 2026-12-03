"""Read persisted research records without loading a retired strategy."""

from sqlalchemy import select

from app.config import settings
from app.models.backtest import ResearchTrial


def view(t):
    return dict(
        runId=t.id,
        strategyVersion=t.terms["strategyVersion"],
        status=t.state,
        evidenceId=t.id if t.report else None,
    )


def scoped(user):
    return select(ResearchTrial).where(
        ResearchTrial.scope == user.scope, ResearchTrial.mode == settings.TRADING_MODE.value
    )
