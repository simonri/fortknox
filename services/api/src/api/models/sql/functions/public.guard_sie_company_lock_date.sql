CREATE FUNCTION public.guard_sie_company_lock_date() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  -- Moving the lock date back, or removing it, only makes more dates
  -- writable. It cannot break an import or undo in flight, and it is how a
  -- held run that a lock date stopped continues (crm#1022).
  IF NEW.bookkeeping_locked_through IS NULL OR (OLD.bookkeeping_locked_through IS NOT NULL
      AND NEW.bookkeeping_locked_through <= OLD.bookkeeping_locked_through) THEN
    RETURN NEW;
  END IF;
  -- A row trigger already owns the settings row. Never wait for a period
  -- owned by a worker that may need those settings; return a retryable lock
  -- conflict. An acquired lock still protects the check through commit.
  PERFORM 1 FROM public.fiscal_periods WHERE company_id = NEW.company_id ORDER BY id FOR UPDATE NOWAIT;
  IF EXISTS (SELECT 1 FROM public.fiscal_periods WHERE company_id = NEW.company_id AND import_hold IS NOT NULL) THEN
    RAISE EXCEPTION 'SIE_IMPORT_HOLD: importen måste slutföras innan bokföringen låses' USING ERRCODE = '55000';
  END IF;
  RETURN NEW;
END;
$$;
