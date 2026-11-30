CREATE FUNCTION public.guard_payment_order_delete() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF OLD.submitted_at IS NULL AND OLD.provider_payment_id IS NULL AND OLD.batch_id IS NULL
     AND OLD.status IN ('draft', 'approved', 'cancelled') THEN
    RETURN OLD;
  END IF;
  -- The teardown runs inside cleanup_sandbox_user (its owner is the current
  -- user there); a sandbox company never holds an order, so this is a window,
  -- not a path anything takes.
  IF current_setting('gnubok.allow_delete', true) = 'true'
     OR (current_setting('gnubok.sandbox_cleanup', true) = 'true'
         AND current_user = (SELECT pg_catalog.pg_get_userbyid(p.proowner) FROM pg_catalog.pg_proc p
                              WHERE p.oid = 'public.cleanup_sandbox_user(uuid)'::pg_catalog.regprocedure)) THEN
    RETURN OLD;
  END IF;
  RAISE EXCEPTION 'payment_orders: an order that was sent to a bank is kept (status %)', OLD.status
    USING ERRCODE = 'check_violation';
END;
$$;
