-- AR-004: prospective observations only. No order, grant, reservation or gate rights.
-- Provision LOGIN as cluster admin; create remaining objects as existing DB owner.
-- Local socket only for append:
-- no password, memberships or broker credentials for the observer login.
CREATE ROLE alt_paper_minute_observer LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE
    NOREPLICATION NOBYPASSRLS PASSWORD NULL;
CREATE ROLE alt_minute_append NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE
    NOREPLICATION NOBYPASSRLS;
CREATE SCHEMA risk_capture;
REVOKE ALL ON SCHEMA risk_capture FROM PUBLIC;
GRANT USAGE ON SCHEMA risk_capture TO alt_paper_minute_observer;
CREATE VIEW risk_capture.bound AS
    SELECT e.scope,e.desk,e.native,e.ref,e.baseline FROM public.pilot_risk_epochs e
    JOIN public.accounts a ON a.id=e.desk AND a.scope=e.scope AND a.broker_account_ref=e.native
    WHERE e.scope='paper:local-strategy-shadow' AND right(e.native,4)='7e7f'
    AND e.ref=:'epoch_ref' AND e.native=:'native_id' AND e.desk=:'desk_id'
    AND e.baseline->>'riskEpoch'='PILOT_RISK_EPOCH_PROTECTED_LEGACY_V1'
    AND a.method='BROKER_READ' AND a.provider='ALPACA' AND a.disconnected_at IS NULL;
GRANT SELECT ON risk_capture.bound TO alt_paper_minute_observer;
DO $$ BEGIN
  IF (SELECT count(*) FROM risk_capture.bound) <> 1 THEN
    RAISE EXCEPTION 'EXACT_OBSERVER_BINDING_REQUIRED';
  END IF;
END $$;
GRANT USAGE,CREATE ON SCHEMA risk_capture TO alt_minute_append;
GRANT SELECT ON risk_capture.bound TO alt_minute_append;
GRANT SELECT(id,scope,account_id,body), INSERT(id,scope,account_id,body)
  ON public.momentum_risk_reads TO alt_minute_append;
CREATE FUNCTION risk_capture.append_minute(ident text, sample_start timestamptz, b jsonb)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,risk_capture,pg_temp AS $$
DECLARE e record; ts timestamptz; m timestamptz; want text; inserted text;
BEGIN
  IF session_user <> 'alt_paper_minute_observer' OR inet_client_addr() IS NOT NULL
    THEN RAISE EXCEPTION 'Local observer login required'; END IF;
  SELECT * INTO STRICT e FROM risk_capture.bound;
  ts := (b->>'at')::timestamptz; m := date_trunc('minute',ts);
  IF (b ?& array['at','native','baselineRef','activityRef','bookRef','holdings']
      AND b->>'native'=e.native AND b->>'baselineRef'=e.ref
      AND b->>'activityRef' ~ '^[0-9a-f]{64}$' AND b->>'bookRef' ~ '^[0-9a-f]{64}$'
      AND jsonb_typeof(b->'holdings')='object' AND ts>=(e.baseline->>'at')::timestamptz
      AND sample_start<=ts AND m=date_trunc('minute',sample_start)
      AND sample_start>=clock_timestamp()-interval '5 seconds' AND ts<=clock_timestamp()
      AND (ts AT TIME ZONE 'America/New_York')::time>=time '09:30'
      AND (ts AT TIME ZONE 'America/New_York')::time<time '16:00'
      AND extract(isodow from ts AT TIME ZONE 'America/New_York')<=5) IS NOT TRUE
  THEN RAISE EXCEPTION 'Stale or misbound minute'; END IF;
  -- Same RFC8785 string-array bytes as standing_sleeve.raw_id(). Only fixed
  -- ASCII tag, installation scope, desk, native ID, digest and UTC minute.
  SELECT encode(sha256(convert_to('['||string_agg(to_json(v)::text,',' ORDER BY ord)||']','UTF8')),'hex')
    INTO want FROM unnest(array['STANDING_MINUTE_V1',e.scope,e.desk,e.native,e.ref,
      to_char(m AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:00')||'+00:00']) WITH ORDINALITY x(v,ord);
  IF ident IS DISTINCT FROM want THEN RAISE EXCEPTION 'Minute ID changed'; END IF;
  INSERT INTO public.momentum_risk_reads(id,scope,account_id,body)
    VALUES(want,e.scope||':protected-legacy-minutes',e.desk,b)
    ON CONFLICT(id) DO NOTHING RETURNING id INTO inserted;
  IF inserted IS NULL AND NOT EXISTS(SELECT FROM public.momentum_risk_reads r
    WHERE r.id=want AND r.scope=e.scope||':protected-legacy-minutes' AND r.account_id=e.desk
      AND r.body->>'native'=e.native AND r.body->>'baselineRef'=e.ref
      AND date_trunc('minute',(r.body->>'at')::timestamptz)=m)
    THEN RAISE EXCEPTION 'Conflicting minute'; END IF;
  RETURN CASE WHEN inserted IS NULL THEN 'ALREADY_RECORDED' ELSE 'INSERTED' END;
END $$;
REVOKE ALL ON FUNCTION risk_capture.append_minute(text,timestamptz,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION risk_capture.append_minute(text,timestamptz,jsonb) TO alt_paper_minute_observer;
ALTER FUNCTION risk_capture.append_minute(text,timestamptz,jsonb) OWNER TO alt_minute_append;
REVOKE CREATE ON SCHEMA risk_capture FROM alt_minute_append;
