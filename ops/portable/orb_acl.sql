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

-- Sequences for identity columns (bigint GENERATED ALWAYS AS IDENTITY).
-- Only orb_universe and orb_volume_baseline have identity columns.
-- orb_reservations, orb_positions, orb_signals, orb_commands, orb_sessions,
-- orb_opening_ranges all use TEXT (sha256 hex) as primary key — no sequences.
GRANT USAGE ON SEQUENCE
    public.orb_universe_id_seq,
    public.orb_volume_baseline_id_seq
    TO alt_paper_executor;

-- Read-only access for the API role (observability only).
-- alt_paper_scanner is optional — grant only if the role exists on this deployment.
GRANT SELECT ON
    public.orb_sessions,
    public.orb_universe,
    public.orb_opening_ranges,
    public.orb_signals,
    public.orb_positions,
    public.orb_reservations
    TO alt_paper_reader;

DO $$ BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='alt_paper_scanner') THEN
    GRANT SELECT ON public.orb_sessions, public.orb_universe, public.orb_opening_ranges,
        public.orb_signals, public.orb_positions, public.orb_reservations TO alt_paper_scanner;
  END IF;
END $$;
