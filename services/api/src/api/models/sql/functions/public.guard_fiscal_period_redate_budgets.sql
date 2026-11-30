CREATE FUNCTION public.guard_fiscal_period_redate_budgets() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_names text;
BEGIN
  IF NEW.period_start IS NOT DISTINCT FROM OLD.period_start
     AND NEW.period_end IS NOT DISTINCT FROM OLD.period_end THEN
    RETURN NEW;
  END IF;

  -- Serialise with every write of the year's budget lines: a grid save holds
  -- its budget FOR UPDATE and a line insert takes FOR KEY SHARE on it
  -- (enforce_budget_line_month), so a line committed while this re-date runs
  -- is waited for and read below, never left outside the new dates.
  PERFORM 1 FROM public.budgets WHERE fiscal_period_id = NEW.id FOR UPDATE;

  SELECT string_agg(DISTINCT format('"%s"', b.name), ', ')
    INTO v_names
    FROM public.budgets b
    JOIN public.budget_lines bl ON bl.budget_id = b.id
   WHERE b.fiscal_period_id = NEW.id
     AND (bl.month < date_trunc('month', NEW.period_start::timestamp)::date OR bl.month > NEW.period_end);

  IF v_names IS NOT NULL THEN
    RAISE EXCEPTION 'Budget % har belopp för månader utanför räkenskapsåret % till %. Ta bort de månaderna ur budgeten först.',
      v_names, NEW.period_start, NEW.period_end
      USING ERRCODE = 'check_violation';
  END IF;

  RETURN NEW;
END;
$$;
