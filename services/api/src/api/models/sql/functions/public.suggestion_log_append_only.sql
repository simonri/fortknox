CREATE FUNCTION public.suggestion_log_append_only() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  -- A row leaves only with what it describes: the foreign-key cascade from its
  -- company, bank line, inbox item or document runs at trigger depth > 1.
  -- gnubok.allow_delete is the operator and sandbox-teardown override used
  -- across the schema. UPDATE has no exception: a decision is recorded once.
  IF TG_OP = 'DELETE'
     AND (pg_trigger_depth() > 1 OR current_setting('gnubok.allow_delete', true) = 'true') THEN
    RETURN OLD;
  END IF;

  RAISE EXCEPTION 'suggestion_log is append-only: % is not allowed', TG_OP;
END;
$$;
