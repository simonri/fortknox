CREATE FUNCTION public.kontantmetod_carry_on_reversal() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_kind text;
  v_invoice_id uuid;
  v_supplier_invoice_id uuid;
  v_reversal_date date;
BEGIN
  SELECT k.kind, k.invoice_id, k.supplier_invoice_id
    INTO v_kind, v_invoice_id, v_supplier_invoice_id
  FROM public.kontantmetod_cutoff_entries k
  WHERE k.journal_entry_id = OLD.id
    AND k.kind IN ('receivable_invoice', 'payable_invoice');

  IF NOT FOUND THEN
    RETURN NULL;
  END IF;

  IF NEW.status = 'cancelled' THEN
    RAISE EXCEPTION 'KONTANTMETOD_CARRY_CANCEL_REFUSED'
      USING ERRCODE = '55000',
            DETAIL = format('verifikat %s is a kontantmetod year-end carry', OLD.id),
            HINT = 'Storno the carry on its own date instead.';
  END IF;

  IF EXISTS (
    SELECT 1 FROM public.journal_entries c
    WHERE c.correction_of_id = OLD.id
      AND c.status = 'posted'
  ) THEN
    RAISE EXCEPTION 'CUTOFF_CARRY_CORRECTION_REFUSED'
      USING ERRCODE = '55000',
            DETAIL = format('verifikat %s is a kontantmetod year-end carry', OLD.id),
            HINT = 'A carry is not corrected: storno it on its own date and run the cut-off again.';
  END IF;

  SELECT r.entry_date INTO v_reversal_date
  FROM public.journal_entries r
  WHERE r.id = NEW.reversed_by_id;

  IF v_reversal_date IS DISTINCT FROM OLD.entry_date THEN
    RAISE EXCEPTION 'CUTOFF_CARRY_REVERSAL_DATE'
      USING ERRCODE = '55000',
            DETAIL = format('the storno of carry %s is dated %s, the carry %s', OLD.id, v_reversal_date, OLD.entry_date),
            HINT = 'Date the storno on the carry''s own date so its moms leaves the same VAT period.';
  END IF;

  IF v_kind = 'receivable_invoice' AND (
    EXISTS (
      SELECT 1 FROM public.invoice_payments p
      WHERE p.invoice_id = v_invoice_id
        AND p.payment_date > OLD.entry_date
    )
    OR EXISTS (
      SELECT 1
      FROM public.invoices cn
      JOIN public.journal_entries cje ON cje.id = cn.journal_entry_id
      WHERE cn.credited_invoice_id = v_invoice_id
        AND cje.status = 'posted'
    )
  ) THEN
    RAISE EXCEPTION 'KONTANTMETOD_CARRY_HAS_SETTLEMENTS'
      USING ERRCODE = '55000',
            DETAIL = format('invoice %s has payments after the year end or a booked credit note against carry %s', v_invoice_id, OLD.id);
  END IF;

  IF v_kind = 'payable_invoice' AND (
    EXISTS (
      SELECT 1 FROM public.supplier_invoice_payments p
      WHERE p.supplier_invoice_id = v_supplier_invoice_id
        AND p.payment_date > OLD.entry_date
    )
    OR EXISTS (
      SELECT 1
      FROM public.supplier_invoices cn
      JOIN public.journal_entries cje ON cje.id = cn.registration_journal_entry_id
      WHERE cn.credited_invoice_id = v_supplier_invoice_id
        AND cje.status = 'posted'
    )
  ) THEN
    RAISE EXCEPTION 'KONTANTMETOD_CARRY_HAS_SETTLEMENTS'
      USING ERRCODE = '55000',
            DETAIL = format('supplier invoice %s has payments after the year end or a booked credit note against carry %s', v_supplier_invoice_id, OLD.id);
  END IF;

  IF v_kind = 'receivable_invoice' THEN
    UPDATE public.invoices
    SET journal_entry_id = NULL
    WHERE id = v_invoice_id
      AND journal_entry_id = OLD.id;
  ELSE
    UPDATE public.supplier_invoices
    SET registration_journal_entry_id = NULL
    WHERE id = v_supplier_invoice_id
      AND registration_journal_entry_id = OLD.id;
  END IF;

  RETURN NULL;
END;
$$;
