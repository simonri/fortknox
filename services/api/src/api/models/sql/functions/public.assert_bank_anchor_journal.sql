CREATE FUNCTION public.assert_bank_anchor_journal(p_company_id uuid, p_transaction_id uuid, p_journal_entry_id uuid, p_settlement_account text, p_amount numeric, p_bank_line boolean) RETURNS void
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
DECLARE v_context jsonb;
BEGIN
  IF p_journal_entry_id IS NULL THEN RETURN; END IF;
  SELECT bank_booking_context INTO v_context FROM public.journal_entries
    WHERE company_id = p_company_id AND id = p_journal_entry_id FOR SHARE NOWAIT;
  IF NOT FOUND THEN RAISE EXCEPTION 'BANK_ANCHOR_JOURNAL_NOT_FOUND' USING ERRCODE = '23503'; END IF;
  IF NOT p_bank_line THEN RETURN; END IF;
  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(v_context) c
    WHERE c->>'transaction_id' = p_transaction_id::text
      AND c->>'settlement_account' IS DISTINCT FROM p_settlement_account
  ) OR NOT EXISTS (
    SELECT 1 FROM public.journal_entry_lines l
    WHERE l.journal_entry_id = p_journal_entry_id AND l.account_number = p_settlement_account
      AND ((p_amount < 0 AND l.credit_amount > 0) OR (p_amount > 0 AND l.debit_amount > 0)
        OR (p_amount = 0 AND (l.credit_amount > 0 OR l.debit_amount > 0)))
  ) THEN
    RAISE EXCEPTION 'BANK_ANCHOR_SETTLEMENT_CHANGED' USING ERRCODE = 'PT409';
  END IF;
END;
$$;
