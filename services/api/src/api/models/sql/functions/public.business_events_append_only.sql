CREATE FUNCTION public.business_events_append_only() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  -- A row leaves only with what it describes: the foreign-key cascade from its
  -- company (and, for a link, its event or verifikat) runs at trigger depth
  -- > 1. gnubok.allow_delete is the operator and sandbox-teardown override
  -- used across the schema. UPDATE has no exception: an event is recorded once.
  IF TG_OP = 'DELETE'
     AND (pg_trigger_depth() > 1 OR current_setting('gnubok.allow_delete', true) = 'true') THEN
    RETURN OLD;
  END IF;

  RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP
    USING ERRCODE = '42501';
END;
$$;
