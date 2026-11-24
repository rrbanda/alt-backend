GRANT SELECT ON spy_smoke_approval TO alt_paper_control,alt_paper_executor;
GRANT INSERT(native,ref,body) ON spy_smoke_approval TO alt_paper_control;
GRANT SELECT,INSERT(ref,event,body) ON spy_smoke_events TO alt_paper_executor;
