CREATE FUNCTION public.guard_bank_connection_aggregator() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF NEW.aggregator IS DISTINCT FROM OLD.aggregator THEN
    RAISE EXCEPTION 'BANK_CONNECTION_AGGREGATOR_IMMUTABLE' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END;
$$;
