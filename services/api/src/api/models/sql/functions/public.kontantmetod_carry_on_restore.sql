CREATE FUNCTION public.kontantmetod_carry_on_restore() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_kind text;
  v_invoice_id uuid;
  v_supplier_invoice_id uuid;
  v_link uuid;
BEGIN
  SELECT k.kind, k.invoice_id, k.supplier_invoice_id
    INTO v_kind, v_invoice_id, v_supplier_invoice_id
  FROM public.kontantmetod_cutoff_entries k
  WHERE k.journal_entry_id = NEW.id
    AND k.kind IN ('receivable_invoice', 'payable_invoice');

  IF NOT FOUND THEN
    RETURN NULL;
  END IF;

  IF EXISTS (
    SELECT 1
    FROM public.kontantmetod_cutoff_entries k
    JOIN public.journal_entries e ON e.id = k.journal_entry_id
    WHERE k.kind = v_kind
      AND k.journal_entry_id <> NEW.id
      AND e.status = 'posted'
      AND (
        (v_kind = 'receivable_invoice' AND k.invoice_id = v_invoice_id)
        OR (v_kind = 'payable_invoice' AND k.supplier_invoice_id = v_supplier_invoice_id)
      )
  ) THEN
    RAISE EXCEPTION 'KONTANTMETOD_CARRY_RESTORE_REFUSED'
      USING ERRCODE = '55000',
            DETAIL = format('invoice %s was carried again after carry %s was stornoed',
                            COALESCE(v_invoice_id, v_supplier_invoice_id), NEW.id);
  END IF;

  IF v_kind = 'receivable_invoice' THEN
    IF EXISTS (SELECT 1 FROM public.invoice_payments p WHERE p.invoice_id = v_invoice_id)
       OR EXISTS (
         SELECT 1
         FROM public.invoices cn
         JOIN public.journal_entries cje ON cje.id = cn.journal_entry_id
         WHERE cn.credited_invoice_id = v_invoice_id
           AND cje.status = 'posted'
       ) THEN
      RAISE EXCEPTION 'KONTANTMETOD_CARRY_RESTORE_REFUSED'
        USING ERRCODE = '55000',
              DETAIL = format('invoice %s has payments or a booked credit note; restoring carry %s would declare its moms again', v_invoice_id, NEW.id);
    END IF;

    SELECT i.journal_entry_id INTO v_link
    FROM public.invoices i
    WHERE i.id = v_invoice_id
    FOR UPDATE;

    IF v_link IS NULL THEN
      UPDATE public.invoices
      SET journal_entry_id = NEW.id
      WHERE id = v_invoice_id
        AND journal_entry_id IS NULL;
    ELSIF v_link <> NEW.id THEN
      RAISE EXCEPTION 'KONTANTMETOD_CARRY_RESTORE_REFUSED'
        USING ERRCODE = '55000',
              DETAIL = format('invoice %s is linked to verifikat %s, not to carry %s', v_invoice_id, v_link, NEW.id);
    END IF;
  ELSE
    IF EXISTS (SELECT 1 FROM public.supplier_invoice_payments p WHERE p.supplier_invoice_id = v_supplier_invoice_id)
       OR EXISTS (
         SELECT 1
         FROM public.supplier_invoices cn
         JOIN public.journal_entries cje ON cje.id = cn.registration_journal_entry_id
         WHERE cn.credited_invoice_id = v_supplier_invoice_id
           AND cje.status = 'posted'
       ) THEN
      RAISE EXCEPTION 'KONTANTMETOD_CARRY_RESTORE_REFUSED'
        USING ERRCODE = '55000',
              DETAIL = format('supplier invoice %s has payments or a booked credit note; restoring carry %s would declare its moms again', v_supplier_invoice_id, NEW.id);
    END IF;

    SELECT si.registration_journal_entry_id INTO v_link
    FROM public.supplier_invoices si
    WHERE si.id = v_supplier_invoice_id
    FOR UPDATE;

    IF v_link IS NULL THEN
      UPDATE public.supplier_invoices
      SET registration_journal_entry_id = NEW.id
      WHERE id = v_supplier_invoice_id
        AND registration_journal_entry_id IS NULL;
    ELSIF v_link <> NEW.id THEN
      RAISE EXCEPTION 'KONTANTMETOD_CARRY_RESTORE_REFUSED'
        USING ERRCODE = '55000',
              DETAIL = format('supplier invoice %s is linked to verifikat %s, not to carry %s', v_supplier_invoice_id, v_link, NEW.id);
    END IF;
  END IF;

  RETURN NULL;
END;
$$;
