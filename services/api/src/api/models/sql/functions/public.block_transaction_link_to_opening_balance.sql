CREATE FUNCTION public.block_transaction_link_to_opening_balance() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_source_type text;
  v_other_booking uuid;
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
  IF v_source_type = 'storno' THEN
    RAISE EXCEPTION 'Cannot link a bank transaction to a storno (%): a storno cancels a verifikat and is no bank movement', NEW.journal_entry_id;
  END IF;

  SELECT tvl.journal_entry_id INTO v_other_booking
  FROM public.transaction_voucher_links tvl
  JOIN public.journal_entries je ON je.id = tvl.journal_entry_id
  WHERE tvl.transaction_id = NEW.id
    AND tvl.role = 'bank_line'
    AND tvl.journal_entry_id <> NEW.journal_entry_id
    AND je.status = 'posted'
    AND je.correction_of_id IS DISTINCT FROM NEW.journal_entry_id
  LIMIT 1;
  IF FOUND THEN
    RAISE EXCEPTION 'Bank transaction % is already booked on verifikat % through a voucher link: a second booking would count the bank row twice', NEW.id, v_other_booking;
  END IF;

  RETURN NEW;
END;
$$;
