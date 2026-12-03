from datetime import UTC, datetime, timedelta

from app.brokers import alpaca_paper as paper


async def observe(bound=None):
    start = datetime.now(UTC)
    a = await paper.read("/account")
    ref = paper.check_identity(a, bound)
    positions = await paper.read("/positions", shape=list)
    orders = await paper.read("/orders", dict(status="open", limit=500, nested="true"), shape=list)
    b = await paper.read("/account")
    paper.check_identity(b, ref)
    end = datetime.now(UTC)
    if (
        len(orders) >= 500
        or start > end
        or end - start > timedelta(seconds=10)
        or any(
            a.get(k) != b.get(k)
            for k in (
                "cash",
                "currency",
                "status",
                "trading_blocked",
                "account_blocked",
                "trade_suspended_by_user",
            )
        )
        or a["currency"] != "USD"
    ):
        raise ValueError("ACCOUNT_SAMPLE_INCOMPLETE_OR_CHANGED")
    return dict(account=b, positions=positions, orders=orders, native=ref, start=start, end=end)
