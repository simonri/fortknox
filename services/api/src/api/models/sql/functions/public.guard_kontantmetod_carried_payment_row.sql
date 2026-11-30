CREATE FUNCTION public.guard_kontantmetod_carried_payment_row() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_carry_id uuid;
  v_carry_date date;
BEGIN
  IF TG_TABLE_NAME = 'invoice_payments' THEN
    SELECT c.journal_entry_id, c.entry_date INTO v_carry_id, v_carry_date
    FROM public.kontantmetod_live_carry(NEW.invoice_id, NULL) c
    ORDER BY c.entry_date DESC
    LIMIT 1;
  ELSE
    SELECT c.journal_entry_id, c.entry_date INTO v_carry_id, v_carry_date
    FROM public.kontantmetod_live_carry(NULL, NEW.supplier_invoice_id) c
    ORDER BY c.entry_date DESC
    LIMIT 1;
  END IF;

  IF v_carry_id IS NOT NULL AND NEW.payment_date <= v_carry_date THEN
    RAISE EXCEPTION 'KONTANTMETOD_CARRIED_PAYMENT_BEFORE_CUTOFF'
      USING ERRCODE = '23514',
            DETAIL = format('payment_date %s is on or before the kontantmetod year-end carry %s dated %s',
                            NEW.payment_date, v_carry_id, v_carry_date),
            HINT = 'The invoice was carried as unpaid at the year end. Storno the carry verifikat on its own date first, then book the payment.';
  END IF;

  RETURN NEW;
END;
$$;
