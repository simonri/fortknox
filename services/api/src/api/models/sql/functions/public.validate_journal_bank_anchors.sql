CREATE FUNCTION public.validate_journal_bank_anchors(p_company_id uuid, p_entry_id uuid) RETURNS void
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
DECLARE v_transaction public.transactions%ROWTYPE; v_ledger text; v_slice numeric;
BEGIN
  PERFORM public.observe_cash_account_company(p_company_id);
  PERFORM 1 FROM public.cash_accounts WHERE company_id = p_company_id ORDER BY id FOR SHARE NOWAIT;
  FOR v_transaction IN
    SELECT t.* FROM public.transactions t WHERE t.company_id = p_company_id AND (
      t.journal_entry_id = p_entry_id
      OR t.id IN (SELECT transaction_id FROM public.transaction_voucher_links
          WHERE company_id = p_company_id AND journal_entry_id = p_entry_id AND role = 'bank_line'
        UNION SELECT transaction_id FROM public.invoice_payments
          WHERE company_id = p_company_id AND journal_entry_id = p_entry_id
        UNION SELECT transaction_id FROM public.supplier_invoice_payments
          WHERE company_id = p_company_id AND journal_entry_id = p_entry_id)
    ) ORDER BY t.id FOR UPDATE OF t NOWAIT
  LOOP
    v_ledger := public.bank_anchor_settlement_account(p_company_id, v_transaction.cash_account_id, v_transaction.currency);
    IF v_transaction.journal_entry_id = p_entry_id
       OR EXISTS (SELECT 1 FROM public.invoice_payments
         WHERE company_id = p_company_id AND journal_entry_id = p_entry_id AND transaction_id = v_transaction.id)
       OR EXISTS (SELECT 1 FROM public.supplier_invoice_payments
         WHERE company_id = p_company_id AND journal_entry_id = p_entry_id AND transaction_id = v_transaction.id)
    THEN
      PERFORM public.assert_bank_anchor_journal(p_company_id, v_transaction.id, p_entry_id, v_ledger, v_transaction.amount, true);
    END IF;
    FOR v_slice IN
      SELECT allocated_amount FROM public.transaction_voucher_links
        WHERE company_id = p_company_id AND journal_entry_id = p_entry_id
          AND transaction_id = v_transaction.id AND role = 'bank_line'
    LOOP
      PERFORM public.assert_bank_anchor_journal(p_company_id, v_transaction.id, p_entry_id, v_ledger, v_slice, true);
    END LOOP;
  END LOOP;
EXCEPTION WHEN lock_not_available THEN
  RAISE EXCEPTION 'CASH_ACCOUNT_OPERATION_BUSY' USING ERRCODE = 'PT409';
END;
$$;
