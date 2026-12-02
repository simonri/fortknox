CREATE FUNCTION public.guard_collected_payment_source() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF COALESCE(OLD.source = 'collections', false) <> COALESCE(NEW.source = 'collections', false)
     AND current_setting('gnubok.collections_rebook', true) IS DISTINCT FROM 'true' THEN
    RAISE EXCEPTION 'COLLECTED_PAYMENT_SOURCE_LOCKED: the source of a payment collected by the collections provider cannot change'
      USING ERRCODE = 'restrict_violation';
  END IF;
  RETURN NEW;
END;
$$;
