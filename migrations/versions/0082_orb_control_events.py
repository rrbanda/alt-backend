"""orb_control_events: append-only audit of every kill-switch transition.

orb_controls holds only the current state (one row). Every pause / resume / kill request
(and every refused one, e.g. go_live) now leaves a row here with who asked, why, the
approving card, and the state before and after (alt-agi spec 0001, K1).

Written by app/orb_control.py as alt_paper_control (the role that already owns UPDATE on
orb_controls); the worker and the reader only read it.

Revision ID: 0082_orb_control_events
Revises: 0081_drop_desk_tables
"""
from alembic import op

revision = "0082_orb_control_events"
down_revision = "0081_drop_desk_tables"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE orb_control_events (
            id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            created_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
            action      text NOT NULL,
            outcome     text NOT NULL,
            refusal     text,
            actor       text NOT NULL,
            card_id     text,
            reason      text NOT NULL,
            before      jsonb NOT NULL,
            after       jsonb NOT NULL,
            CONSTRAINT ck_orb_control_events_action
                CHECK (action IN ('pause', 'resume', 'kill', 'go_live')),
            CONSTRAINT ck_orb_control_events_outcome
                CHECK (outcome IN ('applied', 'refused')),
            CONSTRAINT ck_orb_control_events_refusal
                CHECK ((outcome = 'refused') = (refusal IS NOT NULL))
        )
    """)
    op.execute("CREATE INDEX ix_orb_control_events_created_at ON orb_control_events (created_at)")
    # Append-only: no UPDATE / DELETE grant to any application role.
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'alt_paper_control') THEN
                GRANT SELECT, INSERT ON public.orb_control_events TO alt_paper_control;
                GRANT SELECT ON public.orb_positions TO alt_paper_control;
            END IF;
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'alt_paper_executor') THEN
                GRANT SELECT ON public.orb_control_events TO alt_paper_executor;
            END IF;
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'alt_paper_reader') THEN
                GRANT SELECT ON public.orb_control_events TO alt_paper_reader;
            END IF;
        END
        $$
    """)


def downgrade() -> None:
    op.drop_table("orb_control_events")
