CREATE FUNCTION public.refresh_sales_order_completion(p_order_id uuid) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_company uuid;
  v_trusted boolean;
  v_has_lines boolean;
  v_open_lines boolean;
  v_complete boolean;
BEGIN
  IF p_order_id IS NULL THEN
    RETURN;
  END IF;

  -- Callable by authenticated (the confirm transition invokes it directly),
  -- so it carries the same fail-closed membership gate as the numbering
  -- RPCs. Trigger invocations run under the DML user's claims (a member's)
  -- or under a trusted no-claims connection.
  SELECT company_id INTO v_company FROM public.sales_orders WHERE id = p_order_id;
  IF v_company IS NULL THEN
    RETURN;
  END IF;
  v_trusted := app.current_user_id() IS NULL
    AND (
      COALESCE((CASE WHEN app.current_user_id() IS NOT NULL THEN 'authenticated' END), '') = 'service_role'
      OR ((CASE WHEN app.current_user_id() IS NOT NULL THEN 'authenticated' END) IS NULL AND session_user <> 'authenticator')
    );
  IF NOT v_trusted AND NOT EXISTS (
    SELECT 1 FROM public.company_members
    WHERE user_id = app.current_user_id() AND company_id = v_company
  ) THEN
    RAISE EXCEPTION 'unauthorized: caller is not a member of company %', v_company
      USING ERRCODE = '42501';
  END IF;

  SELECT EXISTS (
    SELECT 1 FROM public.sales_order_items soi
    WHERE soi.sales_order_id = p_order_id AND soi.line_type = 'product' AND soi.quantity > 0
  ) INTO v_has_lines;

  SELECT EXISTS (
    SELECT 1
    FROM public.sales_order_items soi
    WHERE soi.sales_order_id = p_order_id
      AND soi.line_type = 'product'
      AND soi.quantity > 0
      AND soi.quantity > (
        SELECT COALESCE(SUM(ii.quantity), 0)
        FROM public.invoice_items ii
        JOIN public.invoices i ON i.id = ii.invoice_id
        WHERE ii.sales_order_item_id = soi.id
          AND i.status NOT IN ('cancelled', 'credited')
          AND i.credited_invoice_id IS NULL
      )
  ) INTO v_open_lines;

  v_complete := v_has_lines AND NOT v_open_lines;

  UPDATE public.sales_orders so
  SET status = CASE WHEN v_complete THEN 'completed' ELSE 'confirmed' END,
      completed_at = CASE WHEN v_complete THEN COALESCE(so.completed_at, now()) ELSE NULL END
  WHERE so.id = p_order_id
    AND so.status IN ('confirmed', 'completed')
    AND so.status IS DISTINCT FROM (CASE WHEN v_complete THEN 'completed' ELSE 'confirmed' END);
END;
$$;
