GRANT SELECT ON spy_reprice_consents,spy_reprice_claims TO alt_paper_control,alt_paper_executor;
GRANT INSERT(smoke,recurring,ref,body) ON spy_reprice_consents TO alt_paper_control;
GRANT INSERT(consent,cmd,evidence) ON spy_reprice_claims TO alt_paper_executor;
GRANT SELECT ON spy_reprice_responses TO alt_paper_control,alt_paper_executor;
GRANT INSERT(consent,body) ON spy_reprice_responses TO alt_paper_executor;
