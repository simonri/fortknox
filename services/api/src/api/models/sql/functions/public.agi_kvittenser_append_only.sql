CREATE FUNCTION public.agi_kvittenser_append_only() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  -- A receipt leaves only with its company (the cascade runs at trigger
  -- depth > 1) or under the operator and sandbox-teardown override. UPDATE
  -- has no exception: a receipt is kept as received.
  IF TG_OP = 'DELETE'
     AND (pg_trigger_depth() > 1 OR current_setting('gnubok.allow_delete', true) = 'true') THEN
    RETURN OLD;
  END IF;
  RAISE EXCEPTION 'agi_kvittenser is append-only: % is not allowed', TG_OP;
END;
$$;
