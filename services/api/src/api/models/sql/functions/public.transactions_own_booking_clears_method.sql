CREATE FUNCTION public.transactions_own_booking_clears_method() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM public.journal_entries je
    WHERE je.id = NEW.journal_entry_id
      AND je.source_type = 'bank_transaction'
      AND je.source_id = NEW.id
  ) THEN
    NEW.reconciliation_method := NULL;
  END IF;
  RETURN NEW;
END;
$$;
