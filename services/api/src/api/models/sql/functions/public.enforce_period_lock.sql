CREATE FUNCTION public.enforce_period_lock() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_is_closed boolean;
  v_locked_at timestamptz;
  v_period_name text;
BEGIN
  SELECT is_closed, locked_at, name
  INTO v_is_closed, v_locked_at, v_period_name
  FROM public.fiscal_periods
  WHERE id = NEW.fiscal_period_id;

  IF v_is_closed OR v_locked_at IS NOT NULL THEN
    RAISE EXCEPTION 'Cannot write to locked/closed fiscal period "%" (is_closed=%, locked_at=%)',
      v_period_name, v_is_closed, v_locked_at;
  END IF;

  RETURN NEW;
END;
$$;
