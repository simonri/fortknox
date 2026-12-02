CREATE FUNCTION public.guard_invoice_underlag() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    RAISE EXCEPTION 'invoice underlag links are never rewritten: remove the link and add another'
      USING ERRCODE = '23514';
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM public.invoices i
    WHERE i.id = NEW.invoice_id AND i.company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'invoice underlag invoice/company mismatch'
      USING ERRCODE = '23514';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM public.document_attachments d
    WHERE d.id = NEW.document_id AND d.company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'invoice underlag document/company mismatch'
      USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END;
$$;
