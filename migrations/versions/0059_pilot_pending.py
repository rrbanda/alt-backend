"""AR-002/004: pending consent is immutable and never an executable grant."""

from alembic import op

revision = "0059_pilot_pending"
down_revision = "0058_pilot_epoch"


def upgrade():
    # SELECT FOR UPDATE in verify_signer needs UPDATE on one column. Never
    # grant update on public_key_hex, actor, expiry, revoked or scope.
    op.execute("alter table ticket_signers add column serialization_lock boolean")
    op.execute("""CREATE TABLE pilot_pending_consents (
        ref text primary key, scope text not null, desk varchar(64) not null,
        native text not null,generation bigint not null check(generation>=0),
        body jsonb not null,host_uid bigint not null check(host_uid>=0),
        issuer name not null default session_user,
        accepted timestamptz not null default clock_timestamp(),
        foreign key(scope,desk,native) references standing_sleeves(scope,desk,native),
        check(issuer='alt_paper_control' and body ?& array[
            'scope','desk','account','generation','issued','activateBefore','releaseImage']
          and ((body ? 'ownerSignature' and body->>'ownerConsent'='ED25519_CANONICAL_POLICY')
               or (not body ? 'ownerSignature' and body @>
                   '{"ownerConsent":"MAC_OWNER_AUTO_PAPER_V1",
                    "validity":"UNTIL_PAUSED_OR_STOPPED","mode":"PAPER",
                    "activateBefore":"infinity"}'::jsonb)) is true),
        check((body->>'scope',body->>'desk',body->>'account')=(scope,desk,native)
          and body->'generation'=to_jsonb(generation)
          and accepted>=(body->>'issued')::timestamptz
          and accepted<(body->>'issued')::timestamptz+interval '5 minutes'
          and accepted<(body->>'activateBefore')::timestamptz))""")
    op.execute("""CREATE TABLE pilot_pending_revocations (
        ref text primary key references pilot_pending_consents(ref),
        at timestamptz not null default clock_timestamp())""")
    for table in ("pilot_pending_consents", "pilot_pending_revocations"):
        op.execute(f"revoke all on {table} from public")
        op.execute(f"""create trigger preserve_pending before update or delete on {table}
            for each row execute function reject_replay_change()""")
    op.execute("""create function check_pilot_pending_grant() returns trigger language plpgsql as $$
      begin
        if new.policy ? 'activateBefore' and not exists(
          select 1 from pilot_pending_consents c join paper_validation_epochs e using(scope)
          where c.ref=new.id and c.body=new.policy and c.issuer='alt_paper_control'
          and (c.native,c.desk,c.scope,c.generation)=(new.native,new.desk,new.scope,new.generation)
          and c.generation=e.generation and c.accepted<=clock_timestamp()
          and clock_timestamp()<(c.body->>'activateBefore')::timestamptz
          and not exists(select 1 from pilot_pending_revocations v where v.ref=c.ref))
        then raise exception 'Pending consent no longer valid'; end if;
        return new;
      end $$""")
    op.execute(
        "create trigger pilot_pending_guard before insert on standing_grants "
        "for each row execute function check_pilot_pending_grant()"
    )
    op.execute("alter table standing_grants drop constraint standing_grants_generation_check")
    op.execute("""alter table standing_grants add constraint standing_grants_generation_check check
        (generation=0 or (generation>0 and term='LOCAL_ADMIN_UNTIL_STOPPED' and
         policy @> '{"pilotPolicy":"ISOLATED_RANKED_PAPER_V2",
            "automation":"ALT_MOM_RANKED_AUTO_PAPER_PILOT_V1","mode":"PAPER"}'::jsonb
         and policy->'generation' is not distinct from to_jsonb(generation) and (
              (policy @> '{"ownerConsent":"ED25519_CANONICAL_POLICY"}'::jsonb
               and jsonb_typeof(policy->'ownerSignature') is not distinct from 'object')
           or (policy @> '{"ownerConsent":"MAC_OWNER_AUTO_PAPER_V1","activateBefore":"infinity",
               "validity":"UNTIL_PAUSED_OR_STOPPED"}'::jsonb
               and not policy ? 'ownerSignature'))))""")


def downgrade():
    op.execute("""do $$ begin if exists(select 1 from pilot_pending_consents)
        then raise exception 'Preserve pending owner consent history'; end if; end $$""")
    op.execute("drop trigger pilot_pending_guard on standing_grants")
    op.execute("alter table standing_grants drop constraint standing_grants_generation_check")
    op.execute("""alter table standing_grants add constraint standing_grants_generation_check
        check (
        generation=0 or (generation>0 and term='LOCAL_ADMIN_UNTIL_STOPPED' and
        policy @> '{"pilotPolicy":"ISOLATED_RANKED_PAPER_V2",
            "automation":"ALT_MOM_RANKED_AUTO_PAPER_PILOT_V1",
            "mode":"PAPER","ownerConsent":"ED25519_CANONICAL_POLICY"}'::jsonb
        and (policy->'generation') is not distinct from to_jsonb(generation)
        and jsonb_typeof(policy->'ownerSignature') is not distinct from 'object'))""")
    op.execute("drop function check_pilot_pending_grant()")
    op.execute("drop table pilot_pending_revocations,pilot_pending_consents")
    op.execute("alter table ticket_signers drop column serialization_lock")
