"""AR-004: idempotent stop-only requests. Does not modify gates on installation."""

from alembic import op

revision = "0048"
down_revision = "0047"


def upgrade():
    op.execute("""CREATE TABLE public.paper_executor_stops(
        alert_id varchar(64) PRIMARY KEY REFERENCES public.alerts(id),
        position_id varchar(64) NOT NULL REFERENCES public.momentum_run_positions(id),
        requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        principal name NOT NULL DEFAULT session_user,
        generation_before bigint,generation_after bigint)""")
    op.execute("""CREATE FUNCTION public.apply_executor_stop() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
        DECLARE expected bigint; current_epoch bigint;
        BEGIN
          IF session_user <> 'alt_paper_executor' THEN RAISE EXCEPTION 'Executor login required'; END IF;
          SELECT g.generation INTO STRICT expected FROM public.alerts a
          JOIN public.momentum_run_positions p ON p.id=NEW.position_id AND p.account_id=a.account_id
          JOIN public.standing_grants g ON g.id=p.terms->'plan'->>'standingGrant'
            AND g.scope=p.scope AND g.desk=p.account_id AND g.native=p.terms->'plan'->>'account'
          JOIN public.accounts ac ON ac.id=p.account_id AND ac.scope=p.scope
            AND ac.broker_account_ref=g.native
          WHERE a.id=NEW.alert_id AND a.scope='paper:local-strategy-shadow' AND a.scope=p.scope
            AND p.terms->'plan'->>'id'=p.id AND p.terms->'plan'->>'scope'=p.scope
            AND p.terms->'plan'->>'desk'=p.account_id
            AND a.severity='CRITICAL' AND left(a.alert_type,4)='MOM_'
            AND p.terms->'plan'->>'groupMode'='ALT_MOM_STANDING_RANKED_BRACKET_V1';
          -- Gate row BEFORE advisory lock: match the manual UPDATE/trigger lock order.
          PERFORM 1 FROM public.trading_gates WHERE id=1 AND environment='paper'
            AND installation_id='local-strategy-shadow' AND gate_status='FROZEN' FOR UPDATE;
          IF NOT FOUND THEN RAISE EXCEPTION 'Original gate not found'; END IF;
          SELECT generation INTO STRICT current_epoch FROM public.paper_validation_epochs
            WHERE scope='paper:local-strategy-shadow';
          IF expected<>0 OR current_epoch<expected THEN RAISE EXCEPTION 'Invalid generation'; END IF;
          IF current_epoch=expected THEN
            UPDATE public.trading_gates SET gate_status='FROZEN',updated_by='alt_paper_executor',
              updated_at=clock_timestamp() WHERE id=1;
          END IF;
          UPDATE public.paper_executor_stops SET generation_before=current_epoch,
            generation_after=(SELECT generation FROM public.paper_validation_epochs
              WHERE scope='paper:local-strategy-shadow') WHERE alert_id=NEW.alert_id;
          RETURN NULL;
        END $$""")
    op.execute("REVOKE ALL ON FUNCTION public.apply_executor_stop() FROM PUBLIC")
    op.execute("""CREATE TRIGGER apply_executor_stop AFTER INSERT ON public.paper_executor_stops
        FOR EACH ROW EXECUTE FUNCTION public.apply_executor_stop()""")


def downgrade():
    op.execute("""LOCK TABLE public.paper_executor_stops IN ACCESS EXCLUSIVE MODE""")
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM public.paper_executor_stops)
        THEN RAISE EXCEPTION 'Preserve executor stop history'; END IF; END $$""")
    op.execute("DROP TABLE public.paper_executor_stops")
    op.execute("DROP FUNCTION public.apply_executor_stop()")
