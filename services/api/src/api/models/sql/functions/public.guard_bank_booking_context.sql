CREATE FUNCTION public.guard_bank_booking_context() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
DECLARE
  v_context jsonb;
  v_transaction public.transactions%ROWTYPE;
  v_cash public.cash_accounts%ROWTYPE;
  v_target public.cash_accounts%ROWTYPE;
  v_ledger text;
  v_count integer;
  v_target_id uuid;
  v_own_released boolean;
  v_target_live boolean;
BEGIN
  IF TG_OP = 'UPDATE' AND OLD.status IN ('posted', 'reversed')
     AND NEW.bank_booking_context IS DISTINCT FROM OLD.bank_booking_context THEN
    RAISE EXCEPTION 'BANK_BOOKING_CONTEXT_IMMUTABLE' USING ERRCODE = '23514';
  END IF;
  IF NEW.status <> 'posted' OR (TG_OP = 'UPDATE' AND OLD.status = 'posted') THEN
    IF TG_OP = 'UPDATE' AND NEW.status IS DISTINCT FROM OLD.status
       AND OLD.status IN ('posted', 'reversed') THEN
      PERFORM public.observe_cash_account_company(NEW.company_id);
    END IF;
    RETURN NEW;
  END IF;

  -- All posting participates in keeper-history serialization, including
  -- manual/import entries that do not originate from a bank transaction.
  PERFORM public.observe_cash_account_company(NEW.company_id);
  IF NEW.source_type = 'bank_transaction' AND (NEW.source_id IS NULL OR NOT (
    NEW.bank_booking_context @> jsonb_build_array(jsonb_build_object('transaction_id', NEW.source_id))
  )) THEN
    RAISE EXCEPTION 'BANK_BOOKING_CONTEXT_REQUIRED' USING ERRCODE = '23514';
  END IF;
  PERFORM public.validate_journal_bank_anchors(NEW.company_id, NEW.id);
  IF jsonb_array_length(NEW.bank_booking_context) = 0 THEN RETURN NEW; END IF;
  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(NEW.bank_booking_context) c
    WHERE jsonb_typeof(c) <> 'object'
       OR NOT (c ?& ARRAY['transaction_id','cash_account_id','settlement_account','date','amount','currency'])
       OR jsonb_typeof(c->'transaction_id') <> 'string'
       OR jsonb_typeof(c->'cash_account_id') NOT IN ('string','null')
       OR jsonb_typeof(c->'settlement_account') <> 'string'
       OR jsonb_typeof(c->'date') <> 'string'
       OR jsonb_typeof(c->'amount') <> 'number'
       OR jsonb_typeof(c->'currency') <> 'string'
       OR (c ? 'target_cash_account_id' AND jsonb_typeof(c->'target_cash_account_id') <> 'string')
  ) OR EXISTS (
    SELECT 1 FROM jsonb_array_elements(NEW.bank_booking_context) c
    GROUP BY c->>'transaction_id' HAVING count(*) > 1
  ) THEN
    RAISE EXCEPTION 'BANK_BOOKING_CONTEXT_INVALID' USING ERRCODE = '23514';
  END IF;

  -- Same order as ingest and promotion. The company lock also serializes
  -- account creation/configuration once those writers use this protocol.
  PERFORM 1 FROM public.bank_connections WHERE company_id = NEW.company_id ORDER BY id FOR SHARE NOWAIT;
  PERFORM 1 FROM public.cash_accounts WHERE company_id = NEW.company_id ORDER BY id FOR SHARE NOWAIT;
  PERFORM 1 FROM public.transactions t WHERE t.company_id = NEW.company_id
    AND t.id IN (SELECT (c->>'transaction_id')::uuid FROM jsonb_array_elements(NEW.bank_booking_context) c)
    ORDER BY t.id FOR UPDATE NOWAIT;

  FOR v_context IN SELECT c FROM jsonb_array_elements(NEW.bank_booking_context) c ORDER BY c->>'transaction_id' LOOP
    SELECT * INTO v_transaction FROM public.transactions
      WHERE company_id = NEW.company_id AND id = (v_context->>'transaction_id')::uuid;
    IF NOT FOUND OR v_transaction.cash_account_id IS DISTINCT FROM (v_context->>'cash_account_id')::uuid
      OR v_transaction.date IS DISTINCT FROM (v_context->>'date')::date
      OR v_transaction.amount IS DISTINCT FROM (v_context->>'amount')::numeric
      OR COALESCE(v_transaction.currency, 'SEK') IS DISTINCT FROM v_context->>'currency' THEN
      RAISE EXCEPTION 'BANK_BOOKING_SOURCE_CHANGED' USING ERRCODE = 'PT409';
    END IF;

    v_target_id := (v_context->>'target_cash_account_id')::uuid;
    IF v_target_id IS NOT NULL AND v_target_id IS DISTINCT FROM v_transaction.cash_account_id THEN
      SELECT * INTO v_cash FROM public.cash_accounts WHERE company_id = NEW.company_id AND id = v_transaction.cash_account_id;
      SELECT * INTO v_target FROM public.cash_accounts WHERE company_id = NEW.company_id AND id = v_target_id;
      IF v_cash.id IS NULL OR v_target.id IS NULL OR NOT v_target.enabled
        OR nullif(regexp_replace(upper(v_cash.iban), '\s', '', 'g'), '') IS NULL
        OR regexp_replace(upper(v_cash.iban), '\s', '', 'g') IS DISTINCT FROM regexp_replace(upper(v_target.iban), '\s', '', 'g')
        OR v_cash.currency IS DISTINCT FROM v_target.currency
        OR v_target.currency IS DISTINCT FROM COALESCE(v_transaction.currency, 'SEK')
        OR NOT public.cash_transaction_is_movable(NEW.company_id, v_transaction.id) THEN
        RAISE EXCEPTION 'BANK_BOOKING_REBIND_REFUSED' USING ERRCODE = '23514';
      END IF;
      -- Match shouldRepointToSibling: live destination, or released source
      -- with no live sibling. Same-currency, enabled physical siblings only.
      v_target_live := EXISTS (SELECT 1 FROM public.bank_connections b
        WHERE b.id = v_target.bank_connection_id AND b.company_id = NEW.company_id AND b.status = 'active');
      v_own_released := v_cash.bank_connection_id IS NULL OR EXISTS (SELECT 1 FROM public.bank_connections b
        WHERE b.id = v_cash.bank_connection_id AND b.company_id = NEW.company_id AND b.status = 'revoked');
      IF NOT v_target_live AND (NOT v_own_released OR EXISTS (
        SELECT 1 FROM public.cash_accounts c JOIN public.bank_connections b ON b.id = c.bank_connection_id AND b.company_id = c.company_id
        WHERE c.company_id = NEW.company_id AND c.id <> v_cash.id AND c.enabled AND b.status = 'active'
          AND c.currency = v_cash.currency
          AND regexp_replace(upper(c.iban), '\s', '', 'g') = regexp_replace(upper(v_cash.iban), '\s', '', 'g')
      )) THEN
        RAISE EXCEPTION 'BANK_BOOKING_REBIND_REFUSED' USING ERRCODE = '23514';
      END IF;
      UPDATE public.transactions SET cash_account_id = v_target_id WHERE company_id = NEW.company_id AND id = v_transaction.id;
      v_transaction.cash_account_id := v_target_id;
    END IF;

    IF v_transaction.cash_account_id IS NOT NULL THEN
      SELECT ledger_account INTO v_ledger FROM public.cash_accounts
        WHERE company_id = NEW.company_id AND id = v_transaction.cash_account_id AND currency = COALESCE(v_transaction.currency, 'SEK');
      IF NOT FOUND THEN RAISE EXCEPTION 'BANK_BOOKING_CASH_ACCOUNT_MISSING' USING ERRCODE = '23514'; END IF;
    ELSE
      -- Match resolveSettlementAccount's existing unbound-row fallback.
      SELECT count(*), min(ledger_account) INTO v_count, v_ledger FROM public.cash_accounts
        WHERE company_id = NEW.company_id AND enabled AND currency = COALESCE(v_transaction.currency, 'SEK');
      IF v_count <> 1 THEN v_ledger := '1930'; END IF;
    END IF;
    IF v_ledger IS DISTINCT FROM v_context->>'settlement_account' OR NOT EXISTS (
      SELECT 1 FROM public.journal_entry_lines l WHERE l.journal_entry_id = NEW.id AND l.account_number = v_ledger
        AND ((v_transaction.amount < 0 AND l.credit_amount > 0) OR (v_transaction.amount > 0 AND l.debit_amount > 0))
    ) THEN
      RAISE EXCEPTION 'BANK_BOOKING_SETTLEMENT_CHANGED' USING ERRCODE = 'PT409';
    END IF;
  END LOOP;
  RETURN NEW;
EXCEPTION WHEN lock_not_available THEN
  RAISE EXCEPTION 'CASH_ACCOUNT_OPERATION_BUSY' USING ERRCODE = 'PT409';
END;
$$;
