CREATE FUNCTION public.enforce_period_lock_documents() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_is_closed boolean;
  v_locked_at timestamptz;
BEGIN
  -- Only check if linking to a journal entry
  IF NEW.journal_entry_id IS NULL THEN
    RETURN NEW;
  END IF;

  SELECT fp.is_closed, fp.locked_at
  INTO v_is_closed, v_locked_at
  FROM public.journal_entries je
  JOIN public.fiscal_periods fp ON fp.id = je.fiscal_period_id
  WHERE je.id = NEW.journal_entry_id;

  IF v_is_closed OR v_locked_at IS NOT NULL THEN
    RAISE EXCEPTION 'Cannot attach documents to entries in a locked/closed fiscal period';
  END IF;

  RETURN NEW;
END;
$$;
