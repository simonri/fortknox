CREATE FUNCTION public.guard_customer_loss_voucher_lines() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM public.journal_entries je
    WHERE je.id = COALESCE(NEW.journal_entry_id, OLD.journal_entry_id)
      AND je.source_type = 'customer_loss'
  ) THEN
    RAISE EXCEPTION 'CUSTOMER_LOSS_VOUCHER_LOCKED: a customer loss voucher is not corrected in place; reverse it instead'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN COALESCE(NEW, OLD);
END;
$$;
