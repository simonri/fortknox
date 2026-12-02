CREATE FUNCTION public.guard_fiscal_period_redate_entries() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_count integer;
BEGIN
  IF NEW.period_start IS NOT DISTINCT FROM OLD.period_start
     AND NEW.period_end IS NOT DISTINCT FROM OLD.period_end THEN
    RETURN NEW;
  END IF;

  SELECT count(*)
    INTO v_count
    FROM public.journal_entries e
   WHERE e.fiscal_period_id = NEW.id
     AND e.status <> 'cancelled'
     AND e.entry_date BETWEEN OLD.period_start AND OLD.period_end
     AND (e.entry_date < NEW.period_start OR e.entry_date > NEW.period_end);

  IF v_count > 0 THEN
    RAISE EXCEPTION 'FISCAL_PERIOD_DATES_BLOCKED: % verifikationer skulle hamna utanför räkenskapsåret % till %',
      v_count, NEW.period_start, NEW.period_end
      USING ERRCODE = 'check_violation';
  END IF;

  RETURN NEW;
END;
$$;
