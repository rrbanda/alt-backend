"""AR-004: one immutable forward baseline per Paper sleeve, under explicit consent."""

from alembic import op

revision = "0061_forward_risk"
down_revision = "0060_pilot_evidence"


def upgrade():
    op.execute("""create table pilot_risk_epochs(
        scope text not null, desk text not null, native text primary key,
        consent text not null unique references pilot_pending_consents(ref),
        ref text not null unique, baseline jsonb not null, issuer name default session_user not null,
        foreign key(scope,desk,native) references standing_sleeves(scope,desk,native),
        foreign key(consent) references standing_grants(id) deferrable initially deferred,
        check(issuer='alt_paper_control' and baseline->>'riskEpoch'='PILOT_RISK_EPOCH_V2'
              and baseline->>'historyStatus'='INCOMPLETE_UNKNOWN'
              and (baseline->>'native',baseline->>'consent')=(native,consent)))""")
    op.execute("revoke all on pilot_risk_epochs from public")
    op.execute("""create table pilot_cost_receipts(
        seq bigserial primary key,native text not null references pilot_risk_epochs(native),
        ref text not null unique,body jsonb not null,at timestamptz default clock_timestamp(),
        check(body->>'basis'='RECONCILED_PAPER_LEDGER' and body->>'native'=native))""")
    op.execute("revoke all on pilot_cost_receipts from public")
    op.execute("""create table pilot_cash_ties(consent text references pilot_pending_consents(ref),
        observation text not null,ref text not null,body jsonb not null,
        issuer name not null default session_user check(issuer='alt_paper_control'),
        at timestamptz not null default clock_timestamp(),primary key(consent,observation))""")
    op.execute("revoke all on pilot_cash_ties from public")
    op.execute("""create trigger preserve_spy_cash_tie before update or delete on pilot_cash_ties
        for each row execute function reject_replay_change()""")
    op.execute("""create trigger preserve_cost_receipts before update or delete on pilot_cost_receipts
        for each row execute function reject_replay_change()""")
    op.execute("""create trigger preserve_risk_epoch before update or delete on pilot_risk_epochs
        for each row execute function reject_replay_change()""")
    op.execute("""create function require_forward_risk_epoch() returns trigger language plpgsql as $$
        begin
          if new.policy ? 'riskEpochTerms' and not exists(
            select from pilot_risk_epochs where native=new.native and scope=new.scope
            and desk=new.desk and baseline->>'riskEpoch'=new.policy->'riskEpochTerms'->>'version')
          then raise exception 'Forward baseline required'; end if;
          return new;
        end $$""")
    op.execute("""create trigger require_forward_risk_epoch before insert on standing_grants
        for each row execute function require_forward_risk_epoch()""")
    # This desk is provisioned PENDING. Publish its first authenticated account
    # synchronization only with the atomic, owner-authorized baseline receipt.
    op.execute("""create function project_epoch_account_sync() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
          if session_user<>'alt_paper_control' or not exists(
            select from public.pilot_pending_consents c where c.ref=new.consent
            and (c.scope,c.desk,c.native)=(new.scope,new.desk,new.native)
            and c.body->'riskEpochTerms'->>'version'=new.baseline->>'riskEpoch')
          then raise exception 'Bound control receipt required'; end if;
          update public.accounts set sync_status='SYNCED' where id=new.desk and scope=new.scope
          and broker_account_ref=new.native and method='BROKER_READ' and provider='ALPACA'
          and disconnected_at is null and sync_status in ('PENDING','SYNCED');
          if not found then raise exception 'Active account synchronization required'; end if;
          return new;
        end $$""")
    op.execute("revoke all on function project_epoch_account_sync() from public")
    op.execute("""create trigger project_epoch_account_sync after insert on pilot_risk_epochs
        for each row execute function project_epoch_account_sync()""")


def downgrade():
    op.execute("""do $$ begin if exists(select from pilot_risk_epochs)
        then raise exception 'Preserve forward risk history'; end if; end $$""")
    op.execute("drop trigger require_forward_risk_epoch on standing_grants")
    op.execute("drop function require_forward_risk_epoch()")
    op.execute("drop table pilot_cash_ties,pilot_cost_receipts,pilot_risk_epochs")
    op.execute("drop function project_epoch_account_sync()")
