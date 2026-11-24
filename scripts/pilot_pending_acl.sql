GRANT SELECT ON ticket_signers TO alt_paper_control,alt_paper_executor;
GRANT UPDATE(serialization_lock) ON ticket_signers TO alt_paper_control,alt_paper_executor;
GRANT SELECT ON pilot_pending_consents,pilot_pending_revocations TO alt_paper_control;
GRANT SELECT ON pilot_pending_consents,pilot_pending_revocations TO alt_paper_executor;
GRANT SELECT(ref,event,at,body) ON spy_smoke_events TO alt_paper_control;
GRANT SELECT(position_id,command) ON momentum_writes TO alt_paper_control;
GRANT INSERT(ref,scope,desk,native,generation,body,host_uid) ON pilot_pending_consents TO alt_paper_control;
GRANT INSERT(ref) ON pilot_pending_revocations TO alt_paper_control;
