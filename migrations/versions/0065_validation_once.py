"""AR-002/E04: write-once validation review, consent and claim; no trading on install."""

from alembic import op

revision = "0065_validation_once"
down_revision = "0064_trading_approval"

RANKED_END = "AND p.terms->'plan'->>'groupMode'='ALT_MOM_STANDING_RANKED_BRACKET_V1'"
VALIDATION_STOP = """ UNION ALL SELECT (r.body->>'epoch')::bigint
    FROM public.alerts a JOIN public.momentum_run_positions p
    ON p.id=NEW.position_id AND p.account_id=a.account_id AND p.scope=a.scope
    JOIN public.validation_once_consents c ON c.ref=p.id
    JOIN public.validation_once_reviews r ON r.ref=c.ref AND r.native=c.native
    JOIN public.accounts ac ON ac.id=p.account_id AND ac.scope=p.scope AND ac.broker_account_ref=c.native
    WHERE a.id=NEW.alert_id AND a.scope='paper:local-strategy-shadow' AND a.severity='CRITICAL'
    AND left(a.alert_type,4)='MOM_' AND r.scope=p.scope AND r.desk=p.account_id
    AND p.terms->'plan'->>'validationConsent'=c.ref
    AND p.terms->'plan'->>'groupMode'='OWNER_ONCE_PAPER_BRACKET_VALIDATION_V1'
    AND p.terms->'plan'->>'standingGrant' IS NULL"""


def stop(old, new):
    op.execute(
        "do $$ declare src text; begin src:=pg_get_functiondef("
        "'public.apply_executor_stop()'::regprocedure); if strpos(src,$old$"
        + old
        + "$old$)=0 then raise exception 'Unexpected stop procedure'; end if; "
        "execute replace(src,$old$" + old + "$old$,$new$" + new + "$new$); end $$"
    )


def upgrade():
    op.execute("""create table validation_once_reviews(
        ref text primary key, native text not null, desk text not null,scope text not null,
        body jsonb not null, at timestamptz not null default clock_timestamp(),
        issuer name not null default session_user check(issuer='alt_paper_control'),
        foreign key(scope,desk,native) references standing_sleeves(scope,desk,native),
        unique(ref,native),
        check(body @> '{"mode":"PAPER","profile":"OWNER_ONCE_PAPER_BRACKET_VALIDATION_V1",
                        "resultClass":"EXECUTION_VALIDATION_ONLY","symbol":"GILD",
                        "qty": 1,"attempts": 1,"orderClass":"bracket","tif":"gtc"}'::jsonb
           and (body->>'native',body->>'desk',body->>'scope')=(native,desk,scope)
           and body ?& array['native','desk','scope','epoch','image','issued','untilET','fromET',
                             'asset','entryLimit','stop','target','feeReserveUsd']
           and ref ~ '^[0-9a-f]{64}$'))""")
    op.execute("""create table validation_once_consents(
        ref text primary key,native text not null unique,host_uid bigint not null check(host_uid>0),
        issuer name not null default session_user check(issuer='alt_paper_control'),
        at timestamptz not null default clock_timestamp(),
        foreign key(ref,native) references validation_once_reviews(ref,native))""")
    op.execute("""create table validation_once_attempts(
        ref text primary key references validation_once_consents(ref), client text not null unique,
        issuer name not null default session_user check(issuer='alt_paper_executor'),
        at timestamptz not null default clock_timestamp(),
        check(client ~ '^mom-[0-9a-f]{40}$'))""")
    for table in (
        "validation_once_reviews",
        "validation_once_consents",
        "validation_once_attempts",
    ):
        op.execute(f"revoke all on {table} from public")
        op.execute(f"""create trigger immutable_once before update or delete on {table}
            for each row execute function reject_replay_change()""")
    stop(RANKED_END + ";", RANKED_END + VALIDATION_STOP + ";")


def downgrade():
    op.execute("""do $$ begin if exists(select from validation_once_reviews)
        then raise exception 'Preserve validation audit history'; end if; end $$""")
    stop(RANKED_END + VALIDATION_STOP + ";", RANKED_END + ";")
    op.execute(
        "drop table validation_once_attempts,validation_once_consents,validation_once_reviews"
    )
