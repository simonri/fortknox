CREATE FUNCTION public.invoices_converted_source_guard() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_source_type text;
  v_source_company uuid;
  v_source_subtotal numeric;
  v_live_count integer;
  v_invoiced numeric;
BEGIN
  IF NEW.converted_from_id IS NULL OR NEW.status = 'cancelled' THEN
    RETURN NEW;
  END IF;
  IF TG_OP = 'UPDATE'
     AND OLD.status <> 'cancelled'
     AND OLD.converted_from_id IS NOT DISTINCT FROM NEW.converted_from_id THEN
    RETURN NEW;
  END IF;

  SELECT i.document_type, i.company_id, i.subtotal
    INTO v_source_type, v_source_company, v_source_subtotal
  FROM public.invoices i
  WHERE i.id = NEW.converted_from_id
  FOR UPDATE;

  IF v_source_company IS DISTINCT FROM NEW.company_id THEN
    RAISE EXCEPTION 'INVOICE_CONVERT_SOURCE_COMPANY_MISMATCH: source document % does not belong to company %', NEW.converted_from_id, NEW.company_id
      USING ERRCODE = '42501';
  END IF;

  IF v_source_type = 'quote' AND EXISTS (
    SELECT 1 FROM public.sales_orders o
    WHERE o.source_invoice_id = NEW.converted_from_id
      AND o.status <> 'cancelled'
  ) THEN
    RAISE EXCEPTION 'INVOICE_QUOTE_ALREADY_ORDERED: quote % has a live kundorder', NEW.converted_from_id
      USING ERRCODE = 'P0001';
  END IF;

  SELECT count(*), COALESCE(sum(c.subtotal), 0)
    INTO v_live_count, v_invoiced
  FROM public.invoices c
  WHERE c.converted_from_id = NEW.converted_from_id
    AND c.status <> 'cancelled'
    AND c.id <> NEW.id;

  IF v_source_type = 'quote' THEN
    IF v_live_count > 0 AND v_invoiced >= COALESCE(v_source_subtotal, 0) THEN
      RAISE EXCEPTION 'INVOICE_QUOTE_ALREADY_INVOICED: quote % is fully invoiced', NEW.converted_from_id
        USING ERRCODE = 'P0001';
    END IF;
    IF v_invoiced + COALESCE(NEW.subtotal, 0) > COALESCE(v_source_subtotal, 0) THEN
      RAISE EXCEPTION 'INVOICE_QUOTE_PART_OUT_OF_RANGE: invoice % would bill % of quote % with % left', NEW.id, NEW.subtotal, NEW.converted_from_id, COALESCE(v_source_subtotal, 0) - v_invoiced
        USING ERRCODE = 'P0001';
    END IF;
  ELSIF v_live_count > 0 THEN
    RAISE EXCEPTION 'INVOICE_CONVERT_SOURCE_CHANGED: source document % already has a live converted invoice', NEW.converted_from_id
      USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END;
$$;
