CREATE FUNCTION public.unsettle_payment_order_on_supplier_payment_delete() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_order public.payment_orders%ROWTYPE;
  v_other uuid;
BEGIN
  IF NOT EXISTS (SELECT 1 FROM public.payment_orders po WHERE po.supplier_invoice_payment_id = OLD.id) THEN
    RETURN OLD;
  END IF;
  -- The invoices before the orders. A caller that locks the invoice after
  -- deleting its payment row (delete_last_voucher) then finds it already held.
  PERFORM si.id
     FROM public.supplier_invoices si
    WHERE si.id IN (SELECT po.supplier_invoice_id FROM public.payment_orders po
                     WHERE po.supplier_invoice_payment_id = OLD.id)
    ORDER BY si.id
    FOR UPDATE;

  FOR v_order IN
    SELECT * FROM public.payment_orders po
     WHERE po.supplier_invoice_payment_id = OLD.id
     ORDER BY po.id
     FOR UPDATE
  LOOP
    -- Another order open for the invoice, in the one-open-order index's sense.
    -- Under the invoice lock, so an order being created for it is either
    -- committed and seen here, or waits and then sees this one reopened.
    SELECT po.id INTO v_other
      FROM public.payment_orders po
     WHERE po.company_id = v_order.company_id
       AND po.supplier_invoice_id = v_order.supplier_invoice_id
       AND po.id <> v_order.id
       AND (po.status IN ('draft', 'approved', 'submitted', 'awaiting_signature',
                          'awaiting_second_signer', 'accepted')
            OR (po.status = 'executed' AND po.supplier_invoice_payment_id IS NULL AND po.matched_at IS NULL))
     LIMIT 1;

    IF v_other IS NULL THEN
      UPDATE public.payment_orders
         SET supplier_invoice_payment_id = NULL,
             matched_transaction_id = NULL,
             matched_at = NULL
       WHERE id = v_order.id;
      INSERT INTO public.payment_order_events (company_id, payment_order_id, event_type, detail)
      VALUES (v_order.company_id, v_order.id, 'unmatched',
              jsonb_build_object('supplier_invoice_payment_id', OLD.id));
    ELSE
      -- Kept out of the open index (matched_at stays) so the other order
      -- can continue; it still blocks new orders until its debit is matched.
      UPDATE public.payment_orders
         SET supplier_invoice_payment_id = NULL,
             matched_transaction_id = NULL
       WHERE id = v_order.id;
      INSERT INTO public.payment_order_events (company_id, payment_order_id, event_type, detail)
      VALUES (v_order.company_id, v_order.id, 'unmatched',
              jsonb_build_object('supplier_invoice_payment_id', OLD.id, 'kept_closed', true,
                                 'open_payment_order_id', v_other));
    END IF;
    v_other := NULL;
  END LOOP;
  RETURN OLD;
END;
$$;
