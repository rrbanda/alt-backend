"""One distinct Paper smoke authorization. No ticket or order on install."""

from alembic import op

revision = "0057_spy_smoke"
down_revision = "0056_parent_cutoff"


def upgrade():
    op.execute("""create table spy_smoke_approval(
        native text primary key references standing_sleeves(native), ref text unique not null,
        body jsonb not null, issuer name not null default session_user,
        issued timestamptz not null default clock_timestamp(),
        check(issuer='alt_paper_control' and body->>'native'=native and body->>'symbol'='SPY'
        and body->>'incident'='HALT_AND_ALERT' and issued<(body->>'expires')::timestamptz))""")
    op.execute("""create table spy_smoke_events(
        ref text not null references spy_smoke_approval(ref), event text not null, body jsonb not null,
        at timestamptz not null default clock_timestamp(),primary key(ref,event))""")
    for t in ("spy_smoke_approval", "spy_smoke_events"):
        op.execute(f"revoke all on {t} from public")
        op.execute(
            f"create trigger preserve_{t} before update or delete on {t} for each row execute function reject_replay_change()"
        )
    op.execute("""create function spy_incident_stop() returns trigger language plpgsql security definer
        set search_path=pg_catalog,public,pg_temp as $$
        begin
        if new.event='HALT' then
          if session_user<>'alt_paper_executor' or not exists (select 1 from public.spy_smoke_approval a
            join public.spy_smoke_events e on e.ref=a.ref and e.event='ENTRY'
            join public.accounts ac on ac.id=a.body->>'desk' and ac.broker_account_ref=a.native
            where a.ref=new.ref and a.issuer='alt_paper_control' and ac.scope='paper:local-strategy-shadow')
          then raise exception 'Bound smoke intent required'; end if;
          update public.trading_gates set gate_status='FROZEN',updated_at=clock_timestamp(),
             updated_by='spy-smoke-incident' where id=1 and environment='paper' and installation_id='local-strategy-shadow'
             and (gate_status<>'FROZEN' or exists(select 1 from public.paper_validation_epochs
                where scope='paper:local-strategy-shadow' and generation=0));
        end if;
        return null; end $$""")
    op.execute("revoke all on function spy_incident_stop() from public")
    op.execute(
        "create trigger stop_on_smoke_incident after insert on spy_smoke_events for each row execute function spy_incident_stop()"
    )


def downgrade():
    op.execute("""do $$ begin if exists(select 1 from spy_smoke_approval)
        then raise exception 'Preserve smoke history'; end if; end $$""")
    op.execute("drop table spy_smoke_events,spy_smoke_approval")
    op.execute("drop function spy_incident_stop()")
