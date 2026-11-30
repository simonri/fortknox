CREATE FUNCTION public.enforce_fiscal_year_law() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_months integer;
BEGIN
  IF TG_OP = 'UPDATE'
     AND NEW.period_start = OLD.period_start
     AND NEW.period_end = OLD.period_end THEN
    RETURN NEW;
  END IF;

  v_months := (extract(year FROM NEW.period_end)::integer - extract(year FROM NEW.period_start)::integer) * 12
            + (extract(month FROM NEW.period_end)::integer - extract(month FROM NEW.period_start)::integer) + 1;
  IF v_months > 18 THEN
    RAISE EXCEPTION 'FISCAL_PERIOD_TOO_LONG: räkenskapsåret % till % är % månader, högst 18 (BFL 3 kap.)',
      NEW.period_start, NEW.period_end, v_months
      USING ERRCODE = 'check_violation';
  END IF;

  -- SECURITY DEFINER so RLS cannot hide the company and skip the rule.
  IF EXISTS (
    SELECT 1 FROM public.companies c
     WHERE c.id = NEW.company_id
       AND c.entity_type = 'enskild_firma'
  ) THEN
    IF to_char(NEW.period_end, 'MM-DD') <> '12-31' THEN
      RAISE EXCEPTION 'FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR: enskild firma måste ha slutdatum 31 december (BFL 3 kap.), inte %',
        NEW.period_end
        USING ERRCODE = 'check_violation';
    END IF;

    -- The first year is the one no recorded year starts before, as in
    -- enforce_first_of_month_for_subsequent_periods.
    IF to_char(NEW.period_start, 'MM-DD') <> '01-01' AND EXISTS (
      SELECT 1 FROM public.fiscal_periods o
       WHERE o.company_id = NEW.company_id
         AND o.id IS DISTINCT FROM NEW.id
         AND o.period_start < NEW.period_start
    ) THEN
      RAISE EXCEPTION 'FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR: bara det första räkenskapsåret får börja efter 1 januari (BFL 3 kap.), inte %',
        NEW.period_start
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;

  RETURN NEW;
END;
$$;
