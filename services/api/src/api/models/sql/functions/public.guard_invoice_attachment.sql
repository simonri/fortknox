CREATE FUNCTION public.guard_invoice_attachment() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    RAISE EXCEPTION 'invoice attachments are never rewritten: remove the link and add another'
      USING ERRCODE = '23514';
  END IF;

  IF TG_OP = 'INSERT' THEN
    IF NOT EXISTS (
      SELECT 1 FROM public.invoices i
      WHERE i.id = NEW.invoice_id AND i.company_id = NEW.company_id
    ) THEN
      RAISE EXCEPTION 'invoice attachment invoice/company mismatch'
        USING ERRCODE = '23514';
    END IF;
    IF NOT EXISTS (
      SELECT 1 FROM public.document_attachments d
      WHERE d.id = NEW.document_id AND d.company_id = NEW.company_id
    ) THEN
      RAISE EXCEPTION 'invoice attachment document/company mismatch'
        USING ERRCODE = '23514';
    END IF;
    IF public.invoice_attachments_fixed(NEW.invoice_id) THEN
      RAISE EXCEPTION 'invoice attachments are fixed once the invoice is issued or emailed'
        USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
  END IF;

  -- DELETE. The sandbox teardown removes the whole company.
  IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
     AND EXISTS (
       SELECT 1 FROM public.company_settings cs
       WHERE cs.company_id = OLD.company_id AND cs.is_sandbox = true
     ) THEN
    RETURN OLD;
  END IF;

  -- A cascade from a deleted draft: the invoice row is already gone.
  IF NOT EXISTS (SELECT 1 FROM public.invoices i WHERE i.id = OLD.invoice_id) THEN
    RETURN OLD;
  END IF;

  IF public.invoice_attachments_fixed(OLD.invoice_id) THEN
    RAISE EXCEPTION 'retention: an issued or emailed invoice keeps the files it was sent with'
      USING ERRCODE = '23514';
  END IF;

  RETURN OLD;
END;
$$;
