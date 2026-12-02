CREATE FUNCTION public.bank_anchor_settlement_account(p_company_id uuid, p_cash_account_id uuid, p_currency text) RETURNS text
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
DECLARE v_ledger text; v_count integer;
BEGIN
  IF p_cash_account_id IS NOT NULL THEN
    SELECT ledger_account INTO v_ledger FROM public.cash_accounts
      WHERE company_id = p_company_id AND id = p_cash_account_id AND currency = COALESCE(p_currency, 'SEK');
    IF NOT FOUND THEN RAISE EXCEPTION 'BANK_ANCHOR_CASH_ACCOUNT_CHANGED' USING ERRCODE = 'PT409'; END IF;
  ELSE
    SELECT count(*), min(ledger_account) INTO v_count, v_ledger FROM public.cash_accounts
      WHERE company_id = p_company_id AND enabled AND kind = 'bank' AND currency = COALESCE(p_currency, 'SEK');
    IF v_count <> 1 THEN v_ledger := '1930'; END IF;
  END IF;
  RETURN v_ledger;
END;
$$;
