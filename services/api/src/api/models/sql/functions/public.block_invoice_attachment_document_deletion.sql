CREATE FUNCTION public.block_invoice_attachment_document_deletion() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
     AND EXISTS (
       SELECT 1 FROM public.company_settings cs
       WHERE cs.company_id = OLD.company_id AND cs.is_sandbox = true
     ) THEN
    RETURN OLD;
  END IF;

  IF EXISTS (
    SELECT 1 FROM public.invoice_attachments a
    WHERE a.document_id = OLD.id
      AND public.invoice_attachments_fixed(a.invoice_id)
  ) THEN
    RAISE EXCEPTION 'retention: document was sent as an attachment with a customer invoice'
      USING ERRCODE = '23514';
  END IF;

  RETURN OLD;
END;
$$;
