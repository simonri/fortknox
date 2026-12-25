CREATE FUNCTION public.service_request_actor(OUT user_id uuid, OUT actor_type text, OUT actor_label text) RETURNS record
    LANGUAGE plpgsql STABLE
    SET search_path TO ''
    AS $_$
DECLARE
  v_headers text;
  v_actor   jsonb;
BEGIN
  -- The API acts for a person in a transaction it runs without a session user
  -- (DBContext.acting_user_id); the credential is app.actor_type(), which the
  -- callers read first.
  user_id := nullif(current_setting('app.acting_user_id', true), '')::uuid;
  IF user_id IS NOT NULL THEN
    RETURN;
  END IF;

  -- Only the service role may name someone else.
  IF current_setting('role', true) IS DISTINCT FROM 'service_role' THEN
    RETURN;
  END IF;

  -- A request without the header costs no parse and no exception block.
  v_headers := current_setting('request.headers', true);
  IF v_headers IS NULL OR strpos(v_headers, 'x-accounted-actor') = 0 THEN
    RETURN;
  END IF;

  -- Record-only: anything unreadable names nobody instead of failing the write.
  BEGIN
    v_actor := (v_headers::jsonb ->> 'x-accounted-actor')::jsonb;
  EXCEPTION WHEN OTHERS THEN
    RETURN;
  END;
  IF jsonb_typeof(v_actor) IS DISTINCT FROM 'object' THEN
    RETURN;
  END IF;

  IF (v_actor ->> 'user_id') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN
    user_id := (v_actor ->> 'user_id')::uuid;
  END IF;
  -- The values audit_log_actor_type_check allows; anything else names no credential.
  IF (v_actor ->> 'type') IN ('user', 'api_key', 'mcp_oauth', 'cron', 'system', 'agent_chat', 'service_account') THEN
    actor_type := v_actor ->> 'type';
    actor_label := left(nullif(btrim(v_actor ->> 'label'), ''), 200);
  END IF;
END;
$_$;
