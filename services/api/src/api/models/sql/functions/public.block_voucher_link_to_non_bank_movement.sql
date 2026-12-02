CREATE FUNCTION public.block_voucher_link_to_non_bank_movement() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_source_type text;
BEGIN
  IF TG_OP = 'UPDATE' AND NEW.journal_entry_id IS NOT DISTINCT FROM OLD.journal_entry_id THEN
    RETURN NEW;
  END IF;

  SELECT je.source_type INTO v_source_type
  FROM public.journal_entries je
  WHERE je.id = NEW.journal_entry_id
  FOR KEY SHARE;

  IF v_source_type IN ('opening_balance', 'storno') THEN
    RAISE EXCEPTION 'Cannot link a bank transaction to % entry %: it is no bank movement', v_source_type, NEW.journal_entry_id;
  END IF;

  RETURN NEW;
END;
$$;
