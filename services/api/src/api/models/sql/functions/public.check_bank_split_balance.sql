CREATE FUNCTION public.check_bank_split_balance() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_transaction_id uuid;
  v_amount numeric;
  v_mixed boolean;
  v_sum numeric;
BEGIN
  IF TG_OP = 'DELETE' AND NOT EXISTS (
    SELECT 1 FROM public.journal_entries j
     WHERE j.id = OLD.journal_entry_id AND j.status = 'posted'
  ) THEN
    RETURN NULL;
  END IF;

  FOR v_transaction_id IN
    SELECT DISTINCT x FROM unnest(ARRAY[
      CASE WHEN TG_OP <> 'DELETE' THEN NEW.transaction_id END,
      CASE WHEN TG_OP <> 'INSERT' THEN OLD.transaction_id END
    ]) AS x
    WHERE x IS NOT NULL
  LOOP
    SELECT t.amount INTO v_amount FROM public.transactions t WHERE t.id = v_transaction_id;
    -- The transaction itself was deleted (its links cascade with it).
    CONTINUE WHEN NOT FOUND;
    SELECT bool_or(sign(l.allocated_amount) <> sign(v_amount)), sum(l.allocated_amount)
      INTO v_mixed, v_sum
      FROM public.transaction_voucher_links l
     WHERE l.transaction_id = v_transaction_id
       AND l.role = 'bank_line';
    IF v_mixed AND abs(v_sum - v_amount) >= 0.005 THEN
      RAISE EXCEPTION 'BANK_ANCHOR_SPLIT_UNBALANCED' USING ERRCODE = 'PT409';
    END IF;
  END LOOP;
  RETURN NULL;
END;
$$;
