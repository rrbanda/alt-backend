GRANT SELECT ON pilot_incident_proofs TO alt_paper_control,alt_paper_executor;
GRANT INSERT(ref,event,proof,body) ON pilot_incident_proofs TO alt_paper_control;
