CREATE FUNCTION public.enforce_budget_line_month() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_name     text;
  v_archived timestamptz;
  v_start    date;
  v_end      date;
BEGIN
  -- Wait for a re-date of the year in flight (guard_fiscal_period_redate_budgets
  -- locks the year's budgets FOR UPDATE), then read the dates it left.
  PERFORM 1 FROM public.budgets WHERE id = NEW.budget_id FOR KEY SHARE;

  SELECT b.name, b.archived_at, fp.period_start, fp.period_end
    INTO v_name, v_archived, v_start, v_end
    FROM public.budgets b
    JOIN public.fiscal_periods fp ON fp.id = b.fiscal_period_id
   WHERE b.id = NEW.budget_id;

  -- No budget the caller can see: the foreign key refuses the row.
  IF NOT FOUND THEN
    RETURN NEW;
  END IF;

  IF v_archived IS NOT NULL THEN
    RAISE EXCEPTION 'Budgeten "%" är arkiverad och kan inte ändras. Återställ den först.', v_name
      USING ERRCODE = 'check_violation';
  END IF;

  IF NEW.month < date_trunc('month', v_start::timestamp)::date OR NEW.month > v_end THEN
    RAISE EXCEPTION 'Månaden % ligger utanför räkenskapsåret % till % som budgeten "%" gäller.',
      to_char(NEW.month, 'YYYY-MM'), v_start, v_end, v_name
      USING ERRCODE = 'check_violation';
  END IF;

  RETURN NEW;
END;
$$;
