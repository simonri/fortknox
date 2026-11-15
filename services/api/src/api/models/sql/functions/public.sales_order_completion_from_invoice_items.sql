CREATE FUNCTION public.sales_order_completion_from_invoice_items() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_item uuid;
  v_order uuid;
BEGIN
  v_item := COALESCE(NEW.sales_order_item_id, OLD.sales_order_item_id);
  IF v_item IS NULL THEN
    RETURN NULL;
  END IF;
  SELECT sales_order_id INTO v_order FROM public.sales_order_items WHERE id = v_item;
  PERFORM public.refresh_sales_order_completion(v_order);
  -- A re-link from one order line to another refreshes both orders.
  IF TG_OP = 'UPDATE' AND NEW.sales_order_item_id IS DISTINCT FROM OLD.sales_order_item_id
     AND OLD.sales_order_item_id IS NOT NULL THEN
    SELECT sales_order_id INTO v_order FROM public.sales_order_items WHERE id = OLD.sales_order_item_id;
    PERFORM public.refresh_sales_order_completion(v_order);
  END IF;
  RETURN NULL;
END;
$$;
