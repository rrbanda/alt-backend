"""AR-002/004: separate owner consent and irreversible one-attempt claim."""

from alembic import op

revision = "0062_target_reprice"
down_revision = "0061_forward_risk"


def upgrade():
    op.execute("""create table spy_reprice_consents(
        smoke text primary key references spy_smoke_approval(ref),
        recurring text not null references pilot_pending_consents(ref),
        ref text not null unique, body jsonb not null,
        issuer name not null default session_user check(issuer='alt_paper_control'),
        at timestamptz not null default clock_timestamp(),
        check(body->>'smoke'=smoke and body->>'recurring'=recurring
              and body @> '{"procedure":"SPY_NATIVE_TARGET_REPRICE_ONCE_V1",
                            "qty": 1,"symbol":"SPY"}'::jsonb))""")
    op.execute("""create table spy_reprice_claims(
        consent text primary key references spy_reprice_consents(ref),
        cmd jsonb not null, evidence text not null, at timestamptz default clock_timestamp(),
        issuer name not null default session_user check(issuer='alt_paper_executor'))""")
    op.execute("""create table spy_reprice_responses(
        consent text primary key references spy_reprice_claims(consent),
        body jsonb not null, at timestamptz default clock_timestamp(),
        issuer name not null default session_user check(issuer='alt_paper_executor'))""")
    for table in ("spy_reprice_consents", "spy_reprice_claims", "spy_reprice_responses"):
        op.execute(f"revoke all on {table} from public")
        op.execute(f"""create trigger preserve_reprice before update or delete on {table}
            for each row execute function reject_replay_change()""")


def downgrade():
    op.execute("""do $$ begin if exists(select from spy_reprice_consents) then
        raise exception 'Preserve exceptional exit consent'; end if; end $$""")
    op.execute("drop table spy_reprice_responses,spy_reprice_claims,spy_reprice_consents")
