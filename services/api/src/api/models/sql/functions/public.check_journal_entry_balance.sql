CREATE FUNCTION public.check_journal_entry_balance() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_total_debit  numeric;
  v_total_credit numeric;
  v_status       text;
  v_entry_id     uuid;
BEGIN
  -- Determine the entry ID based on trigger context
  IF TG_TABLE_NAME = 'journal_entries' THEN
    v_entry_id := NEW.id;
    v_status := NEW.status;
  ELSE
    v_entry_id := NEW.journal_entry_id;
    SELECT status INTO v_status
    FROM public.journal_entries
    WHERE id = v_entry_id;
  END IF;

  -- Only enforce on posted entries
  IF v_status != 'posted' THEN
    RETURN NEW;
  END IF;

  SELECT COALESCE(SUM(debit_amount), 0), COALESCE(SUM(credit_amount), 0)
  INTO v_total_debit, v_total_credit
  FROM public.journal_entry_lines
  WHERE journal_entry_id = v_entry_id;

  IF ROUND(v_total_debit, 2) != ROUND(v_total_credit, 2) THEN
    RAISE EXCEPTION 'Journal entry % is not balanced: debit=% credit=%',
      v_entry_id, v_total_debit, v_total_credit;
  END IF;

  IF v_total_debit = 0 THEN
    RAISE EXCEPTION 'Journal entry % has zero total', v_entry_id;
  END IF;

  RETURN NEW;
END;
$$;
