CREATE FUNCTION public.guard_customer_loss_voucher_date() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  RAISE EXCEPTION 'CUSTOMER_LOSS_VOUCHER_LOCKED: a customer loss voucher keeps its date; reverse it instead'
    USING ERRCODE = 'check_violation';
END;
$$;
