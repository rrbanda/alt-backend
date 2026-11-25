GRANT SELECT ON validation_once_reviews,validation_once_consents,validation_once_attempts
    TO alt_paper_control,alt_paper_executor;
GRANT INSERT(ref,native,desk,scope,body) ON validation_once_reviews TO alt_paper_control;
GRANT INSERT(ref,native,host_uid) ON validation_once_consents TO alt_paper_control;
GRANT INSERT(ref,client) ON validation_once_attempts TO alt_paper_executor;
