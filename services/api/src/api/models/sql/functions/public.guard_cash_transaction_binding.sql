CREATE FUNCTION public.guard_cash_transaction_binding() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
DECLARE
  v_binding_changed boolean := false;
  v_ledger text;
  v_entry uuid;
BEGIN
  IF TG_OP = 'UPDATE' THEN
    IF NEW.company_id IS DISTINCT FROM OLD.company_id THEN
      RAISE EXCEPTION 'BANK_ANCHOR_COMPANY_CHANGED' USING ERRCODE = '23514';
    END IF;
    v_binding_changed := NEW.cash_account_id IS DISTINCT FROM OLD.cash_account_id;
    IF NOT v_binding_changed
      AND (NEW.journal_entry_id IS NULL OR NEW.journal_entry_id IS NOT DISTINCT FROM OLD.journal_entry_id)
      AND (NEW.invoice_id IS NULL OR NEW.invoice_id IS NOT DISTINCT FROM OLD.invoice_id)
      AND (NEW.supplier_invoice_id IS NULL OR NEW.supplier_invoice_id IS NOT DISTINCT FROM OLD.supplier_invoice_id)
    THEN RETURN NEW; END IF;
  ELSIF NEW.journal_entry_id IS NULL AND NEW.invoice_id IS NULL AND NEW.supplier_invoice_id IS NULL THEN
    -- Ordinary source inserts keep the FK/ingest protocol. No new anchor is
    -- attached here, and taking a company lock would invert ingest's order.
    RETURN NEW;
  END IF;

  PERFORM public.observe_cash_account_company(NEW.company_id);
  PERFORM 1 FROM public.cash_accounts WHERE company_id = NEW.company_id ORDER BY id FOR SHARE NOWAIT;
  IF v_binding_changed AND OLD.cash_account_id IS NOT NULL
     AND NOT public.cash_transaction_is_movable(OLD.company_id, OLD.id)
     AND NOT (
       OLD.journal_entry_id IS NOT NULL
       AND NEW.journal_entry_id IS DISTINCT FROM OLD.journal_entry_id
       AND EXISTS (SELECT 1 FROM public.journal_entries j
         WHERE j.company_id = OLD.company_id AND j.id = OLD.journal_entry_id
           AND j.status IN ('draft', 'cancelled', 'reversed'))
       AND EXISTS (SELECT 1 FROM public.journal_entries j
         WHERE j.company_id = NEW.company_id AND j.id = NEW.journal_entry_id AND j.status = 'posted')
       AND OLD.invoice_id IS NULL AND OLD.supplier_invoice_id IS NULL
       AND NOT EXISTS (SELECT 1 FROM public.transaction_voucher_links a WHERE a.transaction_id = OLD.id)
       AND NOT EXISTS (SELECT 1 FROM public.invoice_payments a WHERE a.transaction_id = OLD.id)
       AND NOT EXISTS (SELECT 1 FROM public.supplier_invoice_payments a WHERE a.transaction_id = OLD.id)
       AND NOT EXISTS (SELECT 1 FROM public.journal_entries j
         WHERE j.company_id = OLD.company_id AND j.status = 'posted'
           AND ((j.source_type = 'bank_transaction' AND j.source_id = OLD.id)
             OR j.bank_booking_context @> jsonb_build_array(jsonb_build_object('transaction_id', OLD.id))))
     ) THEN
    RAISE EXCEPTION 'BANK_ANCHOR_BINDING_IN_USE' USING ERRCODE = 'PT409';
  END IF;
  v_ledger := public.bank_anchor_settlement_account(NEW.company_id, NEW.cash_account_id, NEW.currency);

  IF NEW.invoice_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM public.invoices WHERE company_id = NEW.company_id AND id = NEW.invoice_id
  ) THEN RAISE EXCEPTION 'BANK_ANCHOR_INVOICE_NOT_FOUND' USING ERRCODE = '23503'; END IF;
  IF NEW.supplier_invoice_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM public.supplier_invoices WHERE company_id = NEW.company_id AND id = NEW.supplier_invoice_id
  ) THEN RAISE EXCEPTION 'BANK_ANCHOR_INVOICE_NOT_FOUND' USING ERRCODE = '23503'; END IF;
  PERFORM public.assert_bank_anchor_journal(NEW.company_id, NEW.id, NEW.journal_entry_id, v_ledger, NEW.amount, true);

  IF v_binding_changed THEN
    -- NULL-to-cash adoption must preserve every existing bank claim, including
    -- a posted origin whose final payment/direct/junction link has not arrived.
    FOR v_entry IN
      SELECT journal_entry_id FROM public.transaction_voucher_links
        WHERE company_id = NEW.company_id AND transaction_id = NEW.id AND role = 'bank_line'
      UNION SELECT journal_entry_id FROM public.invoice_payments
        WHERE company_id = NEW.company_id AND transaction_id = NEW.id
      UNION SELECT journal_entry_id FROM public.supplier_invoice_payments
        WHERE company_id = NEW.company_id AND transaction_id = NEW.id
      UNION SELECT j.id FROM public.journal_entries j
        WHERE j.company_id = NEW.company_id AND j.status = 'posted'
          AND ((j.source_type = 'bank_transaction' AND j.source_id = NEW.id)
            OR j.bank_booking_context @> jsonb_build_array(jsonb_build_object('transaction_id', NEW.id)))
    LOOP
      PERFORM public.assert_bank_anchor_journal(NEW.company_id, NEW.id, v_entry, v_ledger, NEW.amount, true);
    END LOOP;
  END IF;
  RETURN NEW;
EXCEPTION WHEN lock_not_available THEN
  RAISE EXCEPTION 'CASH_ACCOUNT_OPERATION_BUSY' USING ERRCODE = 'PT409';
END;
$$;
