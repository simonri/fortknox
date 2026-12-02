CREATE FUNCTION public.guard_kontantmetod_carried_cash_entry() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_carry_id uuid;
BEGIN
  -- Only the transition into 'posted' (or a posted INSERT) is checked.
  IF TG_OP = 'UPDATE' AND OLD.status = 'posted' THEN
    RETURN NEW;
  END IF;
  IF NEW.source_id IS NULL THEN
    RETURN NEW;
  END IF;

  IF NEW.source_type = 'invoice_cash_payment' THEN
    SELECT c.journal_entry_id INTO v_carry_id
    FROM public.kontantmetod_live_carry(NEW.source_id, NULL) c
    LIMIT 1;
  ELSE
    SELECT c.journal_entry_id INTO v_carry_id
    FROM public.kontantmetod_live_carry(NULL, NEW.source_id) c
    LIMIT 1;
  END IF;

  IF v_carry_id IS NOT NULL THEN
    RAISE EXCEPTION 'KONTANTMETOD_CARRIED_INVOICE_CASH_ENTRY'
      USING ERRCODE = '23514',
            DETAIL = format('invoice %s is carried over the year end by verifikat %s', NEW.source_id, v_carry_id),
            HINT = 'A carried invoice is settled against 1510 / 2440 with no moms. Book the payment as a clearing, not as a cash payment.';
  END IF;

  RETURN NEW;
END;
$$;
