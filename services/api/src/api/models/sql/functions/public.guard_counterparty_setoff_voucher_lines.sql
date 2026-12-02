CREATE FUNCTION public.guard_counterparty_setoff_voucher_lines() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM public.journal_entries je
    WHERE je.id = COALESCE(NEW.journal_entry_id, OLD.journal_entry_id)
      AND je.source_type = 'counterparty_setoff'
  ) THEN
    RAISE EXCEPTION 'SETOFF_VOUCHER_LOCKED: a set-off voucher is not corrected in place; reverse it instead'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN COALESCE(NEW, OLD);
END;
$$;
