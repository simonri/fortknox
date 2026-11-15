CREATE FUNCTION public.release_bank_row_when_verifikat_deleted() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'public'
    AS $$
DECLARE
  v_transaction_id uuid;
  v_entry_id uuid;
BEGIN
  IF TG_TABLE_NAME = 'transactions' THEN
    v_transaction_id := OLD.id;
    v_entry_id := OLD.journal_entry_id;
  ELSE
    v_transaction_id := OLD.transaction_id;
    v_entry_id := OLD.journal_entry_id;
  END IF;

  -- The anchor went away, but is the verifikat gone? If it still exists this
  -- is an application write (storno, koppla-bort, the split's lock write,
  -- a link rollback) that owns its own state. One primary-key probe.
  IF v_entry_id IS NULL
     OR EXISTS (SELECT 1 FROM public.journal_entries je WHERE je.id = v_entry_id) THEN
    RETURN NULL;
  END IF;

  -- Re-asserted inside the write, on the final state: a row that kept or
  -- regained any anchor stays as it is. No row is found when the transaction
  -- itself is being deleted (teardown), which is a no-op.
  UPDATE public.transactions t
     SET is_business = NULL,
         category = NULL,
         reconciliation_method = NULL
   WHERE t.id = v_transaction_id
     AND t.is_business = true
     AND t.journal_entry_id IS NULL
     AND NOT public.is_transaction_booked(t.id);

  RETURN NULL;
END;
$$;
