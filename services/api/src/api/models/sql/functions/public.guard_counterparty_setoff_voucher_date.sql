CREATE FUNCTION public.guard_counterparty_setoff_voucher_date() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  RAISE EXCEPTION 'SETOFF_VOUCHER_LOCKED: a set-off voucher keeps its date; reverse it instead'
    USING ERRCODE = 'check_violation';
END;
$$;
