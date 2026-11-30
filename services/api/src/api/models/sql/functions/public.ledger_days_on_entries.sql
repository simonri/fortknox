CREATE FUNCTION public.ledger_days_on_entries() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_lines jsonb;
BEGIN
  SELECT jsonb_agg(jsonb_build_object(
           'company_id', k.company_id, 'fiscal_period_id', k.fiscal_period_id, 'entry_date', k.entry_date,
           'voucher_number', k.voucher_number, 'journal_entry_id', k.id,
           'account_number', l.account_number, 'debit_amount', l.debit_amount,
           'credit_amount', l.credit_amount, 'dimensions', l.dimensions, 's', k.s))
    INTO v_lines
  FROM (
    SELECT o.id, o.company_id, o.fiscal_period_id, o.entry_date, o.voucher_number, -1 AS s
    FROM old_entries o
    JOIN new_entries n ON n.id = o.id
    WHERE o.status IN ('posted', 'reversed')
      AND ((n.status IN ('posted', 'reversed')) IS NOT TRUE
           OR (o.company_id, o.fiscal_period_id, o.entry_date, o.voucher_number)
              IS DISTINCT FROM (n.company_id, n.fiscal_period_id, n.entry_date, n.voucher_number))
    UNION ALL
    SELECT n.id, n.company_id, n.fiscal_period_id, n.entry_date, n.voucher_number, 1 AS s
    FROM old_entries o
    JOIN new_entries n ON n.id = o.id
    WHERE n.status IN ('posted', 'reversed')
      AND ((o.status IN ('posted', 'reversed')) IS NOT TRUE
           OR (o.company_id, o.fiscal_period_id, o.entry_date, o.voucher_number)
              IS DISTINCT FROM (n.company_id, n.fiscal_period_id, n.entry_date, n.voucher_number))
  ) k
  JOIN public.journal_entry_lines l ON l.journal_entry_id = k.id;

  PERFORM public.ledger_days_apply_lines(v_lines);
  RETURN NULL;
END;
$$;
