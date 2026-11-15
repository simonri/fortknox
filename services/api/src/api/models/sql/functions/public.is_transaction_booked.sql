CREATE FUNCTION public.is_transaction_booked(p_transaction_id uuid) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
  SELECT
    EXISTS (
      SELECT 1 FROM public.transactions t
      WHERE t.id = p_transaction_id
        AND t.journal_entry_id IS NOT NULL
    )
    OR EXISTS (
      SELECT 1 FROM public.invoice_payments ip
      WHERE ip.transaction_id = p_transaction_id
    )
    OR EXISTS (
      SELECT 1 FROM public.supplier_invoice_payments sip
      WHERE sip.transaction_id = p_transaction_id
    )
    OR EXISTS (
      SELECT 1 FROM public.transaction_voucher_links tvl
      WHERE tvl.transaction_id = p_transaction_id
    );
$$;
