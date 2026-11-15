CREATE FUNCTION public.enforce_rot_rut_request_reactivation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF OLD.status IN ('cancelled', 'rejected')
     AND NEW.status NOT IN ('cancelled', 'rejected')
     AND EXISTS (
       SELECT 1
       FROM public.rot_rut_payout_request_items mine
       JOIN public.rot_rut_payout_request_items other
         ON other.invoice_id = mine.invoice_id AND other.request_id != mine.request_id
       JOIN public.rot_rut_payout_requests r ON r.id = other.request_id
       WHERE mine.request_id = NEW.id
         AND r.status NOT IN ('cancelled', 'rejected')
     ) THEN
    RAISE EXCEPTION 'Cannot reactivate payout request %: an invoice is already included in another active request',
      NEW.id
      USING ERRCODE = '23505';
  END IF;

  RETURN NEW;
END;
$$;
