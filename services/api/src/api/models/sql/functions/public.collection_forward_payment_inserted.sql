CREATE FUNCTION public.collection_forward_payment_inserted() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_case uuid;
BEGIN
  IF NEW.source IS NOT DISTINCT FROM 'collections' OR NEW.amount IS NULL OR round(NEW.amount, 2) <= 0 THEN
    RETURN NULL;
  END IF;
  v_case := public.collection_forward_case_for_invoice(NEW.company_id, NEW.invoice_id, true);
  IF v_case IS NULL THEN
    RETURN NULL;
  END IF;
  INSERT INTO public.collection_payment_forwards
    (company_id, case_id, kind, invoice_payment_id, amount, payment_date, status)
  VALUES (NEW.company_id, v_case, 'payment', NEW.id, round(NEW.amount, 2), NEW.payment_date, 'pending')
  ON CONFLICT (case_id, invoice_payment_id) WHERE kind = 'payment' DO NOTHING;
  RETURN NULL;
END;
$$;
