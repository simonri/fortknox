CREATE FUNCTION public.autogiro_mandates_refresh_drafts() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  UPDATE public.invoices i
  SET autogiro_payer_number = (
    SELECT m.payer_number
    FROM public.autogiro_mandates m
    WHERE m.company_id = i.company_id
      AND m.customer_id = i.customer_id
      AND m.status = 'active'
    LIMIT 1
  )
  WHERE i.company_id = NEW.company_id
    AND i.status = 'draft'
    AND i.customer_id IN (NEW.customer_id, CASE WHEN TG_OP = 'UPDATE' THEN OLD.customer_id END)
    AND i.autogiro_payer_number IS DISTINCT FROM (
      SELECT m.payer_number
      FROM public.autogiro_mandates m
      WHERE m.company_id = i.company_id
        AND m.customer_id = i.customer_id
        AND m.status = 'active'
      LIMIT 1
    );
  RETURN NULL;
END;
$$;
