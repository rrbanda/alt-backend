"""Invented rates for offline sizing tests; never a provider record."""


def fixture_card(flat="0.01"):
    return dict(
        feeModel="STRESS_2X_SELL_V1",
        feeScope="STRESS_RESERVE_ESTIMATE",
        maxEntryNotionalUsd="5000",
        feeRates=[
            dict(
                code=code,
                side="SELL",
                basis="FLAT",
                rate=flat if code == "COMMISSION" else "0",
                minimumUsd="0",
                capUsd=None,
                roundUpUsd="0.01",
            )
            for code in ("SEC", "TAF", "CAT", "COMMISSION")
        ],
    )
