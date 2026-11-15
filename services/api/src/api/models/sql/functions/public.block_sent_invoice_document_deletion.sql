CREATE FUNCTION public.block_sent_invoice_document_deletion() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF EXISTS (
    SELECT 1
    FROM public.invoice_deliveries d
    WHERE d.document_attachment_id = OLD.id
      AND d.status = 'sent'
  ) THEN
    RAISE EXCEPTION 'retention: document is the exact PDF sent with a customer invoice'
      USING ERRCODE = '23514';
  END IF;
  RETURN OLD;
END;
$$;
