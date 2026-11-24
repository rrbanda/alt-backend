"""AR-004: only the signed ranked pilot can bind a nonzero Paper stop epoch."""

from alembic import op

revision = "0058_pilot_epoch"
down_revision = "0057_spy_smoke"


def stop(old, new):
    op.execute(
        """do $$ declare src text; begin
      src:=pg_get_functiondef('public.apply_executor_stop()'::regprocedure);
      if strpos(src,$a$"""
        + old
        + """$a$)=0 then raise exception 'Unexpected stop procedure'; end if;
      execute replace(src,$a$"""
        + old
        + """$a$,$a$"""
        + new
        + """$a$); end $$"""
    )


def upgrade():
    op.execute("alter table standing_grants drop constraint standing_grants_generation_check")
    op.execute("""alter table standing_grants add constraint standing_grants_generation_check
        check (
        generation=0 or (generation>0 and term='LOCAL_ADMIN_UNTIL_STOPPED' and
        policy @> '{"pilotPolicy":"ISOLATED_RANKED_PAPER_V2",
                    "automation":"ALT_MOM_RANKED_AUTO_PAPER_PILOT_V1",
                    "mode":"PAPER","ownerConsent":"ED25519_CANONICAL_POLICY"}'::jsonb
        and (policy->'generation') is not distinct from to_jsonb(generation)
        and jsonb_typeof(policy->'ownerSignature') is not distinct from 'object'))""")
    # The original executor-stop trigger still requires a valid position/grant/
    # alert chain and a direct executor login. Stop only the matching generation.
    stop("expected<>0 OR current_epoch<expected", "expected<0 OR current_epoch<expected")


def downgrade():
    op.execute("alter table standing_grants drop constraint standing_grants_generation_check")
    op.execute(
        "alter table standing_grants add constraint standing_grants_generation_check "
        "check(generation=0)"
    )
    stop("expected<0 OR current_epoch<expected", "expected<>0 OR current_epoch<expected")
