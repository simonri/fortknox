CREATE FUNCTION public.guard_kontantmetod_carry_link() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_old_link uuid;
BEGIN
  IF TG_TABLE_NAME = 'invoices' THEN
    v_old_link := OLD.journal_entry_id;
  ELSE
    v_old_link := OLD.registration_journal_entry_id;
  END IF;

  IF EXISTS (
    SELECT 1
    FROM public.kontantmetod_cutoff_entries k
    JOIN public.journal_entries e ON e.id = k.journal_entry_id
    WHERE k.journal_entry_id = v_old_link
      AND e.status = 'posted'
      AND (
        (TG_TABLE_NAME = 'invoices' AND k.kind = 'receivable_invoice' AND k.invoice_id = OLD.id)
        OR (TG_TABLE_NAME = 'supplier_invoices' AND k.kind = 'payable_invoice' AND k.supplier_invoice_id = OLD.id)
      )
  ) THEN
    RAISE EXCEPTION 'KONTANTMETOD_CARRY_LINK_LOCKED'
      USING ERRCODE = '55000',
            DETAIL = format('invoice %s is linked to its kontantmetod year-end carry %s', OLD.id, v_old_link),
            HINT = 'Storno the carry on its own date; that releases the link.';
  END IF;

  RETURN NEW;
END;
$$;
