CREATE FUNCTION public.party_person_private_history_append_only() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  -- A row leaves only with its party or company (the cascade runs at trigger
  -- depth > 1) or under the operator and sandbox-teardown override.
  IF TG_OP = 'DELETE'
     AND (pg_trigger_depth() > 1 OR current_setting('gnubok.allow_delete', true) = 'true') THEN
    RETURN OLD;
  END IF;
  RAISE EXCEPTION 'SHARE_REGISTER_APPEND_ONLY: earlier particulars of a holder are kept as they were (% refused)', TG_OP
    USING ERRCODE = 'check_violation';
END;
$$;
