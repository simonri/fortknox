CREATE FUNCTION public.enforce_sales_order_item_quantity_floor() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_invoiced numeric;
BEGIN
  IF NEW.quantity >= OLD.quantity THEN
    RETURN NEW;
  END IF;

  SELECT COALESCE(SUM(ii.quantity), 0)
  INTO v_invoiced
  FROM public.invoice_items ii
  JOIN public.invoices i ON i.id = ii.invoice_id
  WHERE ii.sales_order_item_id = NEW.id
    AND i.status NOT IN ('cancelled', 'credited')
    AND i.credited_invoice_id IS NULL;

  IF NEW.quantity < v_invoiced THEN
    RAISE EXCEPTION 'SALES_ORDER_QUANTITY_BELOW_INVOICED: order line % has % invoiced, cannot reduce to %',
      NEW.id, v_invoiced, NEW.quantity
      USING ERRCODE = 'check_violation';
  END IF;

  RETURN NEW;
END;
$$;
