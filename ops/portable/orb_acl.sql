-- ALT-ORB-01 database privilege grants.
-- Apply as schema administrator AFTER migration 0066_orb_schema.
-- The orb-worker runs as alt_paper_executor.

GRANT SELECT, INSERT, UPDATE ON
    public.orb_sessions,
    public.orb_universe,
    public.orb_volume_baseline,
    public.orb_opening_ranges,
    public.orb_signals,
    public.orb_positions,
    public.orb_reservations,
    public.orb_commands
    TO alt_paper_executor;

-- Sequences for identity columns
GRANT USAGE ON SEQUENCE
    public.orb_universe_id_seq,
    public.orb_volume_baseline_id_seq,
    public.orb_reservations_id_seq
    TO alt_paper_executor;

-- Read-only access for the API and scanner roles (observability only)
GRANT SELECT ON
    public.orb_sessions,
    public.orb_universe,
    public.orb_opening_ranges,
    public.orb_signals,
    public.orb_positions,
    public.orb_reservations
    TO alt_paper_reader, alt_paper_scanner;
