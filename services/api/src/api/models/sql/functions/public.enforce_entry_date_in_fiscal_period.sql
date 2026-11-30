CREATE FUNCTION public.enforce_entry_date_in_fiscal_period() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_start date;
  v_end date;
  v_name text;
BEGIN
  IF NEW.status = 'cancelled' THEN
    RETURN NEW;
  END IF;

  IF TG_OP = 'UPDATE'
     AND NEW.entry_date IS NOT DISTINCT FROM OLD.entry_date
     AND NEW.fiscal_period_id IS NOT DISTINCT FROM OLD.fiscal_period_id
     AND NOT (OLD.status = 'draft' AND NEW.status = 'posted') THEN
    RETURN NEW;
  END IF;

  SELECT fp.period_start, fp.period_end, fp.name
    INTO v_start, v_end, v_name
    FROM public.fiscal_periods fp
   WHERE fp.id = NEW.fiscal_period_id;

  IF NOT FOUND OR NEW.entry_date BETWEEN v_start AND v_end THEN
    RETURN NEW;
  END IF;

  IF NEW.reverses_id IS NOT NULL AND EXISTS (
    SELECT 1
      FROM public.journal_entries o
     WHERE o.id = NEW.reverses_id
       AND o.entry_date = NEW.entry_date
       AND o.fiscal_period_id = NEW.fiscal_period_id
  ) THEN
    RETURN NEW;
  END IF;

  RAISE EXCEPTION 'ENTRY_DATE_OUTSIDE_FISCAL_PERIOD: verifikationsdatumet % ligger utanför räkenskapsåret % (% till %)',
    NEW.entry_date, v_name, v_start, v_end
    USING ERRCODE = 'check_violation';
END;
$$;
