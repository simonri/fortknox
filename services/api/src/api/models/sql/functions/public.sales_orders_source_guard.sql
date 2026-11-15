CREATE FUNCTION public.sales_orders_source_guard() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_source_type text;
  v_source_company uuid;
BEGIN
  IF NEW.source_invoice_id IS NULL OR NEW.status = 'cancelled' THEN
    RETURN NEW;
  END IF;
  IF TG_OP = 'UPDATE'
     AND OLD.status <> 'cancelled'
     AND OLD.source_invoice_id IS NOT DISTINCT FROM NEW.source_invoice_id THEN
    RETURN NEW;
  END IF;

  SELECT i.document_type, i.company_id INTO v_source_type, v_source_company
  FROM public.invoices i
  WHERE i.id = NEW.source_invoice_id
  FOR UPDATE;

  IF v_source_company IS DISTINCT FROM NEW.company_id THEN
    RAISE EXCEPTION 'SALES_ORDER_SOURCE_COMPANY_MISMATCH: source document % does not belong to company %', NEW.source_invoice_id, NEW.company_id
      USING ERRCODE = '42501';
  END IF;

  IF v_source_type = 'quote' AND EXISTS (
    SELECT 1 FROM public.invoices c
    WHERE c.converted_from_id = NEW.source_invoice_id
      AND c.status <> 'cancelled'
  ) THEN
    RAISE EXCEPTION 'INVOICE_QUOTE_ALREADY_INVOICED: quote % has a live converted invoice', NEW.source_invoice_id
      USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END;
$$;
