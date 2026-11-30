CREATE FUNCTION public.ledger_days_on_lines() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_lines jsonb;
BEGIN
  IF TG_OP = 'INSERT' THEN
    SELECT jsonb_agg(jsonb_build_object(
             'company_id', e.company_id, 'fiscal_period_id', e.fiscal_period_id, 'entry_date', e.entry_date,
             'voucher_number', e.voucher_number, 'journal_entry_id', e.id,
             'account_number', n.account_number, 'debit_amount', n.debit_amount,
             'credit_amount', n.credit_amount, 'dimensions', n.dimensions, 's', 1))
      INTO v_lines
    FROM new_lines n
    JOIN public.journal_entries e ON e.id = n.journal_entry_id
    WHERE e.status IN ('posted', 'reversed');
  ELSIF TG_OP = 'DELETE' THEN
    SELECT jsonb_agg(jsonb_build_object(
             'company_id', e.company_id, 'fiscal_period_id', e.fiscal_period_id, 'entry_date', e.entry_date,
             'voucher_number', e.voucher_number, 'journal_entry_id', e.id,
             'account_number', o.account_number, 'debit_amount', o.debit_amount,
             'credit_amount', o.credit_amount, 'dimensions', o.dimensions, 's', -1))
      INTO v_lines
    FROM old_lines o
    JOIN public.journal_entries e ON e.id = o.journal_entry_id
    WHERE e.status IN ('posted', 'reversed');
  ELSE
    SELECT jsonb_agg(jsonb_build_object(
             'company_id', e.company_id, 'fiscal_period_id', e.fiscal_period_id, 'entry_date', e.entry_date,
             'voucher_number', e.voucher_number, 'journal_entry_id', e.id,
             'account_number', x.account_number, 'debit_amount', x.debit_amount,
             'credit_amount', x.credit_amount, 'dimensions', x.dimensions, 's', x.s))
      INTO v_lines
    FROM (
      SELECT o.journal_entry_id, o.account_number, o.debit_amount, o.credit_amount, o.dimensions, -1 AS s
      FROM old_lines o
      UNION ALL
      SELECT n.journal_entry_id, n.account_number, n.debit_amount, n.credit_amount, n.dimensions, 1 AS s
      FROM new_lines n
    ) x
    JOIN public.journal_entries e ON e.id = x.journal_entry_id
    WHERE e.status IN ('posted', 'reversed');
  END IF;

  PERFORM public.ledger_days_apply_lines(v_lines);
  RETURN NULL;
END;
$$;
