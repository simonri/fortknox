CREATE FUNCTION public.guard_kontantmetod_cutoff_entry() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_pair_kind text;
BEGIN
  IF current_user NOT IN ('anon', 'authenticated', 'service_role') THEN
    RETURN NEW;
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM public.journal_entries e
    WHERE e.id = NEW.journal_entry_id
      AND e.company_id = NEW.company_id
      AND e.source_type = 'year_end'
      AND e.source_id = NEW.fiscal_period_id
  ) THEN
    RAISE EXCEPTION 'kontantmetod cut-off marker must reference a year_end journal entry in the same company, anchored to the closed period'
      USING ERRCODE = '23514';
  END IF;

  v_pair_kind := CASE NEW.kind
    WHEN 'receivable_reversal' THEN 'receivable'
    WHEN 'payable_reversal' THEN 'payable'
  END;

  IF v_pair_kind IS NOT NULL AND NOT EXISTS (
    SELECT 1
    FROM public.kontantmetod_cutoff_entries k
    WHERE k.company_id = NEW.company_id
      AND k.fiscal_period_id = NEW.fiscal_period_id
      AND k.kind = v_pair_kind
      AND NOT EXISTS (
        (SELECT account_number, debit_amount, credit_amount
           FROM public.journal_entry_lines WHERE journal_entry_id = NEW.journal_entry_id)
        EXCEPT ALL
        (SELECT account_number, credit_amount, debit_amount
           FROM public.journal_entry_lines WHERE journal_entry_id = k.journal_entry_id)
      )
      AND NOT EXISTS (
        (SELECT account_number, credit_amount, debit_amount
           FROM public.journal_entry_lines WHERE journal_entry_id = k.journal_entry_id)
        EXCEPT ALL
        (SELECT account_number, debit_amount, credit_amount
           FROM public.journal_entry_lines WHERE journal_entry_id = NEW.journal_entry_id)
      )
  ) THEN
    RAISE EXCEPTION 'kontantmetod vändning marker requires an already marked cut-off for the same period whose verifikat it mirrors line for line'
      USING ERRCODE = '23514';
  END IF;

  RETURN NEW;
END;
$$;
