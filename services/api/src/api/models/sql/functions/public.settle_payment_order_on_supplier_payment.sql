CREATE FUNCTION public.settle_payment_order_on_supplier_payment() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $_$
DECLARE
  v_order  public.payment_orders%ROWTYPE;
  v_found  boolean := false;
  v_e2e    text;
  v_by     text;
BEGIN
  IF NEW.supplier_invoice_id IS NULL OR NEW.company_id IS NULL THEN
    RETURN NEW;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM public.payment_orders po
                  WHERE po.company_id = NEW.company_id
                    AND po.supplier_invoice_id = NEW.supplier_invoice_id
                    AND po.supplier_invoice_payment_id IS NULL) THEN
    RETURN NEW;
  END IF;
  IF NEW.transaction_id IS NOT NULL THEN
    SELECT t.end_to_end_id INTO v_e2e
      FROM public.transactions t
     WHERE t.id = NEW.transaction_id AND t.company_id = NEW.company_id;
  END IF;

  -- The invoice before the order.
  PERFORM si.id
     FROM public.supplier_invoices si
    WHERE si.id = NEW.supplier_invoice_id AND si.company_id = NEW.company_id
      FOR UPDATE;

  -- The bank row names this order: proof the bank executed it.
  IF v_e2e IS NOT NULL THEN
    SELECT * INTO v_order
      FROM public.payment_orders po
     WHERE po.company_id = NEW.company_id
       AND po.supplier_invoice_id = NEW.supplier_invoice_id
       AND (lower(po.end_to_end_id) = lower(v_e2e)
            OR EXISTS (SELECT 1 FROM public.payment_order_events e
                        WHERE e.payment_order_id = po.id
                          AND e.company_id = po.company_id
                          AND e.event_type = 'submitted'
                          AND lower(e.detail ->> 'previous_end_to_end_id') = lower(v_e2e)))
       AND po.supplier_invoice_payment_id IS NULL
       AND po.status IN ('submitted', 'awaiting_signature', 'awaiting_second_signer', 'accepted', 'executed')
       AND abs(po.amount - NEW.amount) <= 0.01
     FOR UPDATE;
    v_found := FOUND;
    v_by := 'end_to_end_id';
  END IF;

  -- Otherwise only an order the bank reported executed, and never by a row
  -- that carries another of our end-to-end ids.
  IF NOT v_found AND (v_e2e IS NULL OR v_e2e !~* '^ACC[0-9a-f]{32}$') THEN
    SELECT * INTO v_order
      FROM public.payment_orders po
     WHERE po.company_id = NEW.company_id
       AND po.supplier_invoice_id = NEW.supplier_invoice_id
       AND po.supplier_invoice_payment_id IS NULL
       AND po.status = 'executed'
       AND abs(po.amount - NEW.amount) <= 0.01
     ORDER BY po.created_at DESC
     LIMIT 1
     FOR UPDATE;
    v_found := FOUND;
    v_by := 'amount';
  END IF;
  IF NOT v_found THEN
    RETURN NEW;
  END IF;

  UPDATE public.payment_orders
     SET status = 'executed',
         executed_at = COALESCE(executed_at, now()),
         outcome_unknown_at = NULL,
         supplier_invoice_payment_id = NEW.id,
         matched_transaction_id = NEW.transaction_id,
         matched_at = now()
   WHERE id = v_order.id;

  INSERT INTO public.payment_order_events
    (company_id, payment_order_id, event_type, from_status, to_status, detail)
  VALUES
    (NEW.company_id, v_order.id, 'matched', v_order.status, 'executed',
     jsonb_build_object('supplier_invoice_payment_id', NEW.id, 'transaction_id', NEW.transaction_id, 'by', v_by));
  RETURN NEW;
END;
$_$;
