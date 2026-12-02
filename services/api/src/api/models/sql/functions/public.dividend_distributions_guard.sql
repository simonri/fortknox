CREATE FUNCTION public.dividend_distributions_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_dividend uuid;
  v_status text;
BEGIN
  IF pg_trigger_depth() > 1 OR current_setting('gnubok.allow_delete', true) = 'true' THEN
    RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
  END IF;
  v_dividend := CASE WHEN TG_OP = 'DELETE' THEN OLD.dividend_id ELSE NEW.dividend_id END;
  SELECT status INTO v_status FROM public.dividends WHERE id = v_dividend;
  IF v_status IS DISTINCT FROM 'decided' THEN
    RAISE EXCEPTION 'DIVIDEND_FROZEN: the split of a booked dividend never changes'
      USING ERRCODE = 'check_violation';
  END IF;
  IF TG_OP = 'UPDATE' AND NEW.dividend_id IS DISTINCT FROM OLD.dividend_id THEN
    SELECT status INTO v_status FROM public.dividends WHERE id = OLD.dividend_id;
    IF v_status IS DISTINCT FROM 'decided' THEN
      RAISE EXCEPTION 'DIVIDEND_FROZEN: the split of a booked dividend never changes'
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
END;
$$;
