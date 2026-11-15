CREATE FUNCTION public.enforce_single_active_rot_rut_request() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
  v_request_company uuid;
  v_invoice_company uuid;
BEGIN
  SELECT company_id INTO v_request_company
  FROM public.rot_rut_payout_requests
  WHERE id = NEW.request_id;

  SELECT company_id INTO v_invoice_company
  FROM public.invoices
  WHERE id = NEW.invoice_id;

  IF v_invoice_company IS NULL OR v_invoice_company != v_request_company THEN
    RAISE EXCEPTION 'Invoice % does not belong to the same company as payout request %',
      NEW.invoice_id, NEW.request_id;
  END IF;

  IF EXISTS (
    SELECT 1
    FROM public.rot_rut_payout_request_items i
    JOIN public.rot_rut_payout_requests r ON r.id = i.request_id
    WHERE i.invoice_id = NEW.invoice_id
      AND i.id != NEW.id
      AND r.status NOT IN ('cancelled', 'rejected')
  ) THEN
    RAISE EXCEPTION 'Invoice % is already included in an active rot/rut payout request',
      NEW.invoice_id
      USING ERRCODE = '23505';
  END IF;

  RETURN NEW;
END;
$$;
