CREATE FUNCTION public.ledger_days_on_entry_delete() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_lines jsonb;
BEGIN
  IF OLD.status IN ('posted', 'reversed') THEN
    SELECT jsonb_agg(jsonb_build_object(
             'company_id', OLD.company_id, 'fiscal_period_id', OLD.fiscal_period_id, 'entry_date', OLD.entry_date,
             'voucher_number', OLD.voucher_number, 'journal_entry_id', OLD.id,
             'account_number', l.account_number, 'debit_amount', l.debit_amount,
             'credit_amount', l.credit_amount, 'dimensions', l.dimensions, 's', -1))
      INTO v_lines
    FROM public.journal_entry_lines l
    WHERE l.journal_entry_id = OLD.id;
    PERFORM public.ledger_days_apply_lines(v_lines);
  END IF;
  RETURN OLD;
END;
$$;
