CREATE FUNCTION public.share_register_events_append_only() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  -- An entry leaves only with its company (the cascade runs at trigger
  -- depth > 1) or under the operator and sandbox-teardown override.
  IF TG_OP = 'DELETE'
     AND (pg_trigger_depth() > 1 OR current_setting('gnubok.allow_delete', true) = 'true') THEN
    RETURN OLD;
  END IF;
  RAISE EXCEPTION 'SHARE_REGISTER_APPEND_ONLY: the aktiebok is append-only (% refused); correct with a rattelse entry', TG_OP
    USING ERRCODE = 'check_violation';
END;
$$;
