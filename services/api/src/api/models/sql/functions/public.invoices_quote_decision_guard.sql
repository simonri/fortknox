CREATE FUNCTION public.invoices_quote_decision_guard() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
  IF OLD.document_type = 'quote'
     AND OLD.quote_status = 'accepted'
     AND NEW.quote_status IS DISTINCT FROM 'accepted'
  THEN
    IF EXISTS (
      SELECT 1 FROM public.invoices i
      WHERE i.converted_from_id = OLD.id
        AND i.status <> 'cancelled'
    ) THEN
      RAISE EXCEPTION 'INVOICE_QUOTE_ALREADY_INVOICED: quote % has a live converted invoice', OLD.id
        USING ERRCODE = 'P0001';
    END IF;
    IF EXISTS (
      SELECT 1 FROM public.sales_orders o
      WHERE o.source_invoice_id = OLD.id
        AND o.status <> 'cancelled'
    ) THEN
      RAISE EXCEPTION 'INVOICE_QUOTE_ALREADY_ORDERED: quote % has a live kundorder', OLD.id
        USING ERRCODE = 'P0001';
    END IF;
  END IF;
  RETURN NEW;
END;
$$;
