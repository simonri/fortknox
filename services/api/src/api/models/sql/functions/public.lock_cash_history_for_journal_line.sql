CREATE FUNCTION public.lock_cash_history_for_journal_line() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
DECLARE v_company_id uuid;
BEGIN
  FOR v_company_id IN SELECT DISTINCT j.company_id FROM public.journal_entries j
    WHERE j.id IN (CASE WHEN TG_OP <> 'INSERT' THEN OLD.journal_entry_id END,
                   CASE WHEN TG_OP <> 'DELETE' THEN NEW.journal_entry_id END)
    ORDER BY j.company_id
  LOOP
    PERFORM public.observe_cash_account_company(v_company_id);
  END LOOP;
  PERFORM 1 FROM public.journal_entries j
    WHERE j.id IN (CASE WHEN TG_OP <> 'INSERT' THEN OLD.journal_entry_id END,
                   CASE WHEN TG_OP <> 'DELETE' THEN NEW.journal_entry_id END)
    ORDER BY j.id FOR UPDATE NOWAIT;
  IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
EXCEPTION WHEN lock_not_available THEN
  RAISE EXCEPTION 'CASH_ACCOUNT_OPERATION_BUSY' USING ERRCODE = 'PT409';
END;
$$;
