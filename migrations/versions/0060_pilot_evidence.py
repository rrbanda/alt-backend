"""AR-002/004: corroboration of individual, immutable smoke incident occurrences."""

from alembic import op

revision = "0060_pilot_evidence"
down_revision = "0059_pilot_pending"


def upgrade():
    op.execute("""create table pilot_incident_proofs(
        ref text not null, event text not null, proof text not null, body jsonb not null,
        issuer name not null default session_user check(issuer='alt_paper_control'),
        recorded timestamptz not null default clock_timestamp(),
        primary key(ref,event), foreign key(ref,event) references spy_smoke_events(ref,event),
        check(event like 'INCIDENT:%' and body->>'event'=event and body->>'ref'=ref
              and proof ~ '^[0-9a-f]{64}$'))""")
    op.execute("revoke all on pilot_incident_proofs from public")
    op.execute("""create trigger preserve_pilot_incident_proofs before update or delete
        on pilot_incident_proofs for each row execute function reject_replay_change()""")
    # The deployed GET-only monitor uses ON CONFLICT DO NOTHING with an
    # event ID derived from the reason. Preserve subsequent occurrences too.
    op.execute("""create function distinguish_smoke_incident() returns trigger
        language plpgsql as $$ begin
          if new.event like 'INCIDENT:%' then
            perform pg_advisory_xact_lock(hashtextextended(new.ref||new.event,0));
            if exists(select 1 from spy_smoke_events where ref=new.ref and event=new.event)
            then new.event:=new.event||':occ:'||gen_random_uuid()::text; end if;
          end if; return new; end $$""")
    op.execute("""create trigger distinguish_smoke_incident before insert on spy_smoke_events
        for each row execute function distinguish_smoke_incident()""")


def downgrade():
    op.execute("""do $$ begin if exists(select from pilot_incident_proofs) then
        raise exception 'Preserve incident evidence'; end if; end $$""")
    op.execute("drop table pilot_incident_proofs")
    op.execute("drop trigger distinguish_smoke_incident on spy_smoke_events")
    op.execute("drop function distinguish_smoke_incident()")
