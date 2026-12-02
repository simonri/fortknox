CREATE FUNCTION public.kontantmetod_live_carry(p_invoice_id uuid, p_supplier_invoice_id uuid) RETURNS TABLE(journal_entry_id uuid, entry_date date, fiscal_period_id uuid)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT k.journal_entry_id, e.entry_date, k.fiscal_period_id
  FROM public.kontantmetod_cutoff_entries k
  JOIN public.journal_entries e ON e.id = k.journal_entry_id
  WHERE e.status = 'posted'
    AND (
      (p_invoice_id IS NOT NULL
        AND k.kind = 'receivable_invoice'
        AND k.invoice_id = p_invoice_id
        AND EXISTS (
          SELECT 1 FROM public.invoices i
          WHERE i.id = k.invoice_id AND i.journal_entry_id = k.journal_entry_id
        ))
      OR
      (p_supplier_invoice_id IS NOT NULL
        AND k.kind = 'payable_invoice'
        AND k.supplier_invoice_id = p_supplier_invoice_id
        AND EXISTS (
          SELECT 1 FROM public.supplier_invoices si
          WHERE si.id = k.supplier_invoice_id
            AND si.registration_journal_entry_id = k.journal_entry_id
        ))
    )
$$;
