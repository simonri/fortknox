CREATE FUNCTION public.sales_order_completion_from_invoice_status() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
  IF NEW.status IS DISTINCT FROM OLD.status THEN
    -- Resolve the affected orders through the LINE links, not the header
    -- back-pointer, so a hand-linked line on an invoice without
    -- sales_order_id still keeps its order's completion honest.
    PERFORM public.refresh_sales_order_completion(o.sales_order_id)
    FROM (
      SELECT DISTINCT soi.sales_order_id
      FROM public.invoice_items ii
      JOIN public.sales_order_items soi ON soi.id = ii.sales_order_item_id
      WHERE ii.invoice_id = NEW.id
    ) o;
  END IF;
  RETURN NULL;
END;
$$;
