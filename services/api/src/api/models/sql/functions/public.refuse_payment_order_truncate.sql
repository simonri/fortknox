CREATE FUNCTION public.refuse_payment_order_truncate() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  RAISE EXCEPTION '% cannot be truncated: payment history is kept', TG_TABLE_NAME
    USING ERRCODE = 'check_violation';
END;
$$;
