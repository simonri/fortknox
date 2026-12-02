CREATE FUNCTION public.guard_payment_order_event_change() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF (OLD.payment_order_id IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM public.payment_orders po WHERE po.id = OLD.payment_order_id))
       OR (OLD.payment_order_id IS NULL AND OLD.batch_id IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM public.payment_order_batches b WHERE b.id = OLD.batch_id)) THEN
      RETURN OLD;
    END IF;
    IF current_setting('gnubok.allow_delete', true) = 'true'
       OR (current_setting('gnubok.sandbox_cleanup', true) = 'true'
           AND current_user = (SELECT pg_catalog.pg_get_userbyid(p.proowner) FROM pg_catalog.pg_proc p
                                WHERE p.oid = 'public.cleanup_sandbox_user(uuid)'::pg_catalog.regprocedure)) THEN
      RETURN OLD;
    END IF;
  END IF;
  RAISE EXCEPTION 'payment_order_events are append-only'
    USING ERRCODE = 'check_violation';
END;
$$;
