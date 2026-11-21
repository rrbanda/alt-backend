from decimal import Decimal as D
import pytest
from sqlalchemy import text
from app.services.instrument_underwriting import priced_terms
from app.services.momentum_pnl import overrun
from tests.tickets.fee_fixture import fixture_card


def test_stress_sale_and_cent_rounding_applied_per_charge_per_whole_share_fill():
    card = fixture_card("0")
    sec, taf, cat, commission = card["feeRates"]
    sec.update(basis="PRINCIPAL", rate="0.00003")
    taf.update(basis="SHARES", rate="0.0002", capUsd="8")
    cat.update(side="BOTH", rate="0.00001", basis="SHARES")
    commission.update(minimumUsd="0.05", rate="0.2", capUsd="0.1")
    # At $200 stressed sale: SEC .006 -> .01; TAF .01; CAT .01 each side; commission .10.
    terms = priced_terms(card, D("100"), 3)
    assert D(terms["feeUsd"]) == D(".42")
    assert terms["feeReserveBasis"]["stressedSaleUsdPerShare"] == "200"
    sec.update(rate="0.001")
    assert D(priced_terms(card, D("100"), 3)["feeUsd"]) == D("0.99")
    with pytest.raises(ValueError):
        priced_terms(card, D("5000"), 2)
    with pytest.raises(ValueError):
        priced_terms(card | dict(feeRates=card["feeRates"][:3]), D("100"), 1)


async def test_overrun_uses_actual_attribution_dedupes_and_leaves_protection_alone(db):
    await db.execute(
        text("""insert into accounts(id,scope,type,name,sync_status)
        values('desk','test','TAXABLE','fixture','SYNCED')""")
    )
    for fee, src in ((None, None), ("1.21", "statement"), ("1.21", "statement")):
        await overrun(db, "test", "desk", "swing-1", "0.80", fee, src)
    row = (
        await db.execute(
            text("""select severity, alert_type, acknowledged_at from alerts
                             where account_id='desk'""")
        )
    ).one()
    assert row == ("CRITICAL", "PAPER_FEE_RESERVE_EXCEEDED", None)
