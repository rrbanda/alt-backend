-- Add to the existing verified Paper roles. No receipt/approval permission for the executor.
GRANT SELECT ON standing_probes, paper_validation_handoff_status, mechanical_pairs_v2,
 mechanical_check_claims, mechanical_check_results, mechanical_authority_v2,
 mechanical_revocations_v2 TO alt_paper_control;
REVOKE INSERT(native,original,original_client,pinned_disposition,successor,successor_client,proposal)
 ON mechanical_pairs_v2 FROM alt_paper_control;
REVOKE INSERT(successor,ref,terms,close_ref) ON mechanical_authority_v2 FROM alt_paper_control;
GRANT INSERT(successor) ON mechanical_revocations_v2 TO alt_paper_control;
GRANT SELECT ON paper_validation_handoff_status, mechanical_pairs_v2, mechanical_check_claims,
 mechanical_check_results, mechanical_authority_v2, mechanical_revocations_v2,
 mechanical_claims_v2, mechanical_observations_v2 TO alt_paper_executor;
-- Retired installation has no successor grants/claims. Do not grant command writes.
GRANT INSERT(native,observed_at,receipt,blocked) ON mechanical_observations_v2 TO alt_paper_executor;
GRANT USAGE ON SEQUENCE mechanical_observations_v2_seq_seq TO alt_paper_executor;
