CREATE FUNCTION public.validate_invoice_delivery_tenant() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
    FROM public.invoices i
    WHERE i.id = NEW.invoice_id
      AND i.company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'invoice delivery invoice/company mismatch'
      USING ERRCODE = '23514';
  END IF;

  IF NEW.document_attachment_id IS NOT NULL AND NOT EXISTS (
    SELECT 1
    FROM public.document_attachments da
    WHERE da.id = NEW.document_attachment_id
      AND da.company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'invoice delivery document/company mismatch'
      USING ERRCODE = '23514';
  END IF;

  RETURN NEW;
END;
$$;
