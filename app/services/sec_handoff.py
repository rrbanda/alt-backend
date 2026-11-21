"""AR-001/002/004. Verify a server-underwritten signal refers to the scheduled filing.

CIK identifies an issuer, never a tradable instrument. The underwriting producer
must resolve a dated security mapping and write the qualified signal with the
derived ID. An old ticket or matching ticker cannot stand in for that decision.
"""

from uuid import UUID

from sqlalchemy import select

from app.models.strategy import ActivationRun, DeskScan, StrategyActivation
from app.research.decisions import digest
from app.research.sec_yoy import BASIC_VERSION, VERSION
from app.services.sec_sessions import entry_window


def funded_signal_id(batch_id, desk_signal, asset_id, version=VERSION):
    return digest([version, batch_id, desk_signal, str(UUID(asset_id))])


async def validate(db, user, ref, signal, account_id, quote):
    from app.services.ticket_service import deny

    if not ref or not ref.scheduled_run or not ref.desk_signal:
        deny("SEC_SCHEDULED_FILING_REQUIRED")
    packet = (
        await db.execute(
            select(ActivationRun, DeskScan, StrategyActivation)
            .join(DeskScan, DeskScan.id == ActivationRun.scan_id)
            .join(StrategyActivation, StrategyActivation.id == ActivationRun.activation_id)
            .where(
                ActivationRun.id == ref.scheduled_run,
                ActivationRun.version.in_([VERSION, BASIC_VERSION]),
                ActivationRun.revision == ref.activation_revision,
                StrategyActivation.id == ref.activation_id,
                StrategyActivation.actor == user.id,
                StrategyActivation.scope == user.scope,
                StrategyActivation.account_id == account_id,
                StrategyActivation.mode == "PAPER",
                StrategyActivation.version == ActivationRun.version,
                DeskScan.mode == "PAPER",
                DeskScan.scope == user.scope,
            )
        )
    ).one_or_none()
    if not packet:
        deny("SEC_SCHEDULE_BINDING_MISMATCH")
    run, batch, activation = packet
    choices = [s for s in batch.selections if s["signalId"] == ref.desk_signal]
    evidence = batch.evidence.get(ref.desk_signal, {})
    if (
        len(choices) != 1
        or run.session != batch.session
        or batch.result.get("strategyVersion") != run.version
        or evidence.get("strategyVersion") != run.version
        or not evidence.get("citations")
    ):
        deny("SEC_FILING_EVIDENCE_MISSING")
    s = choices[0]
    event = digest(
        [
            user.scope,
            user.id,
            activation.mode,
            account_id,
            run.version,
            s["instrumentId"],
            evidence["citations"][0],
        ]
    )
    if ref.source_event_key != event or not any(
        d.get("eventKey") == event and d.get("signalId") == ref.desk_signal
        for d in run.result.get("orderDecisions", [])
    ):
        deny("SEC_FILING_EVENT_MISMATCH")
    if s.get("eligibility") != "ACTIONABLE" or evidence.get("vetoes") != []:
        deny("SEC_FILING_NOT_QUALIFIED")
    if run.version == BASIC_VERSION:
        from app.models.opening import BasicObservation
        from app.research.sec_basic_entry import window

        row = await db.get(BasicObservation, digest([run.id, ref.desk_signal]))
        op, deadline = window(entry_window(batch.session))
        if (
            not row
            or not row.outcome
            or row.outcome.get("state") != "PRICE_CHECK_PASSED"
            or row.outcome.get("quoteRef") != quote.source_ref
            or row.outcome.get("assetId") != quote.instrument_id
            or not op <= quote.observed_at < deadline
        ):
            deny("BASIC_OBSERVATION_MISMATCH")
    try:
        expected = funded_signal_id(batch.id, ref.desk_signal, quote.instrument_id, run.version)
    except (ValueError, TypeError):
        deny("SEC_NATIVE_ASSET_REQUIRED")
    if (
        signal.id != expected
        or quote.instrument_id != signal.instrument_id
        or signal.display_ticker != s["symbol"]
        or entry_window(batch.session) != (quote.session_open, quote.session_close)
    ):
        deny("SEC_FUNDED_SIGNAL_MISMATCH")
