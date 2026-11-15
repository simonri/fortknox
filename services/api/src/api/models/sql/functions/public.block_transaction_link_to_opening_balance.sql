CREATE FUNCTION public.block_transaction_link_to_opening_balance() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_source_type text;
BEGIN
  IF NEW.journal_entry_id IS NULL THEN
    RETURN NEW;
  END IF;
  IF TG_OP = 'UPDATE' AND NEW.journal_entry_id IS NOT DISTINCT FROM OLD.journal_entry_id THEN
    RETURN NEW;
  END IF;

  SELECT je.source_type INTO v_source_type
  FROM public.journal_entries je
  WHERE je.id = NEW.journal_entry_id
  FOR KEY SHARE;

  IF v_source_type = 'opening_balance' THEN
    RAISE EXCEPTION 'Cannot link a bank transaction to an opening balance entry (%): an ingaende balans predates the bank feed', NEW.journal_entry_id;
  END IF;

  RETURN NEW;
END;
$$;
