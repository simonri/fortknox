CREATE FUNCTION public.guard_cash_transaction_anchor() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
DECLARE v_transaction public.transactions%ROWTYPE; v_ledger text; v_bank_line boolean := true; v_amount numeric;
BEGIN
  IF NEW.transaction_id IS NULL THEN RETURN NEW; END IF;
  IF TG_OP = 'UPDATE' AND NEW.company_id IS NOT DISTINCT FROM OLD.company_id
    AND NEW.transaction_id IS NOT DISTINCT FROM OLD.transaction_id
    AND NEW.journal_entry_id IS NOT DISTINCT FROM OLD.journal_entry_id
    AND (TG_TABLE_NAME <> 'transaction_voucher_links' OR (
      to_jsonb(NEW)->'role' IS NOT DISTINCT FROM to_jsonb(OLD)->'role'
      AND sign((to_jsonb(NEW)->>'allocated_amount')::numeric)
        IS NOT DISTINCT FROM sign((to_jsonb(OLD)->>'allocated_amount')::numeric)))
  THEN RETURN NEW; END IF;
  PERFORM public.observe_cash_account_company(NEW.company_id);
  PERFORM 1 FROM public.cash_accounts WHERE company_id = NEW.company_id ORDER BY id FOR SHARE NOWAIT;
  SELECT * INTO v_transaction FROM public.transactions
    WHERE company_id = NEW.company_id AND id = NEW.transaction_id FOR UPDATE NOWAIT;
  IF NOT FOUND THEN RAISE EXCEPTION 'BANK_ANCHOR_TRANSACTION_NOT_FOUND' USING ERRCODE = '23503'; END IF;
  v_ledger := public.bank_anchor_settlement_account(NEW.company_id, v_transaction.cash_account_id, v_transaction.currency);
  v_amount := v_transaction.amount;
  IF TG_TABLE_NAME = 'transaction_voucher_links' THEN
    v_bank_line := NEW.role = 'bank_line';
    -- The slice this verifikat settles, in its own direction: a 1:N split
    -- may net verifikat booked in both directions into one bank row.
    v_amount := NEW.allocated_amount;
  END IF;
  PERFORM public.assert_bank_anchor_journal(NEW.company_id, v_transaction.id, NEW.journal_entry_id,
    v_ledger, v_amount, v_bank_line);
  RETURN NEW;
EXCEPTION WHEN lock_not_available THEN
  RAISE EXCEPTION 'CASH_ACCOUNT_OPERATION_BUSY' USING ERRCODE = 'PT409';
END;
$$;
