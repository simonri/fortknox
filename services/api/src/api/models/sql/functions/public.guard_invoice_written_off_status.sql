CREATE FUNCTION public.guard_invoice_written_off_status() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF current_setting('gnubok.customer_loss_status', true) = 'true' THEN
    RETURN NEW;
  END IF;
  IF TG_OP = 'INSERT' THEN
    IF NEW.status = 'written_off' THEN
      RAISE EXCEPTION 'INVOICE_WRITTEN_OFF_STATUS_LOCKED: an invoice is written off only by a recorded customer loss'
        USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status
     AND (OLD.status = 'written_off' OR NEW.status = 'written_off') THEN
    RAISE EXCEPTION 'INVOICE_WRITTEN_OFF_STATUS_LOCKED: the written-off status changes only through a recorded customer loss or its storno'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
