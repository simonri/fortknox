CREATE FUNCTION public.enforce_sales_order_item_invoiced_qty() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_ordered numeric;
  v_item_company uuid;
  v_invoice_company uuid;
  v_invoice_status text;
  v_other numeric;
BEGIN
  IF NEW.sales_order_item_id IS NULL THEN
    RETURN NEW;
  END IF;

  SELECT soi.quantity, soi.company_id
  INTO v_ordered, v_item_company
  FROM public.sales_order_items soi
  WHERE soi.id = NEW.sales_order_item_id
  FOR UPDATE;

  IF NOT FOUND THEN
    RAISE EXCEPTION 'SALES_ORDER_ITEM_NOT_FOUND: order line % does not exist', NEW.sales_order_item_id
      USING ERRCODE = 'foreign_key_violation';
  END IF;

  SELECT i.company_id, i.status
  INTO v_invoice_company, v_invoice_status
  FROM public.invoices i
  WHERE i.id = NEW.invoice_id;

  IF v_invoice_company IS DISTINCT FROM v_item_company THEN
    RAISE EXCEPTION 'SALES_ORDER_ITEM_COMPANY_MISMATCH: invoice and order line belong to different companies'
      USING ERRCODE = 'check_violation';
  END IF;

  -- A line on an already cancelled/credited invoice does not count and is
  -- not counted against; nothing to enforce.
  IF v_invoice_status IN ('cancelled', 'credited') THEN
    RETURN NEW;
  END IF;

  SELECT COALESCE(SUM(ii.quantity), 0)
  INTO v_other
  FROM public.invoice_items ii
  JOIN public.invoices i ON i.id = ii.invoice_id
  WHERE ii.sales_order_item_id = NEW.sales_order_item_id
    AND ii.id <> NEW.id
    AND i.status NOT IN ('cancelled', 'credited')
    AND i.credited_invoice_id IS NULL;

  IF v_other + NEW.quantity > v_ordered THEN
    RAISE EXCEPTION 'SALES_ORDER_OVER_INVOICED: order line % has % of % already invoiced, cannot add %',
      NEW.sales_order_item_id, v_other, v_ordered, NEW.quantity
      USING ERRCODE = 'check_violation';
  END IF;

  RETURN NEW;
END;
$$;
