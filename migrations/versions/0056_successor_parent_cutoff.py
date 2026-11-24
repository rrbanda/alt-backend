"""Add one native-parent cancellation claim to the existing v2 journal."""

from alembic import op

revision = "0056_parent_cutoff"
down_revision = "0055_trial_claims"


def check(kinds):
    op.execute("ALTER TABLE mechanical_claims_v2 DROP CONSTRAINT mechanical_claims_v2_kind_check")
    op.execute(
        "ALTER TABLE mechanical_claims_v2 ADD CONSTRAINT mechanical_claims_v2_kind_check CHECK(kind IN ("
        + kinds
        + "))"
    )


BASE = "'ENTRY','CANCEL_PAIR','IOC','RECOVERY_OCO'"


def upgrade():
    check(BASE + ",'CANCEL_PARENT'")
    op.execute("""create function check_successor_parent_cutoff() returns trigger language plpgsql as $$
        begin
            if NEW.kind='CANCEL_PARENT' and not exists (
                select 1 from mechanical_authority_v2 a join mechanical_claims_v2 c using(successor)
                where a.successor=NEW.successor and c.kind='ENTRY' and c.preflight=NEW.preflight
                and NEW.claimed_at>=(a.terms->>'cancelAt')::timestamptz
                and NEW.command->>'ticket'=NEW.successor and NEW.command->>'parent' is not null
            ) then raise exception 'Missing originating parent claim or cutoff'; end if;
            return NEW;
        end $$""")
    op.execute("""create trigger require_parent_cutoff before insert on mechanical_claims_v2
        for each row execute function check_successor_parent_cutoff()""")
    change(
        "WHEN 'CANCEL_PAIR' THEN 'ENTRY'",
        "WHEN 'CANCEL_PARENT' THEN 'ENTRY' WHEN 'CANCEL_PAIR' THEN 'ENTRY'",
    )


def change(old, new):
    op.execute(
        "DO $$ DECLARE src text; BEGIN src:=pg_get_functiondef('mechanical_claim_binding()'::regprocedure); "
        + "IF strpos(src,$a$"
        + old
        + "$a$)=0 THEN RAISE EXCEPTION 'Unknown claim trigger'; END IF; "
        + "EXECUTE replace(src,$a$"
        + old
        + "$a$,$a$"
        + new
        + "$a$); END $$"
    )


def downgrade():
    check(BASE)
    change(
        "WHEN 'CANCEL_PARENT' THEN 'ENTRY' WHEN 'CANCEL_PAIR' THEN 'ENTRY'",
        "WHEN 'CANCEL_PAIR' THEN 'ENTRY'",
    )
    op.execute("drop trigger require_parent_cutoff on mechanical_claims_v2")
    op.execute("drop function check_successor_parent_cutoff()")
