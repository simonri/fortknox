CREATE FUNCTION public.cancel_open_payment_orders_for_closed_invoice() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  WITH cancelled AS (
    UPDATE public.payment_orders po
       SET status = 'cancelled',
           cancelled_at = now()
     WHERE po.company_id = NEW.company_id
       AND po.supplier_invoice_id = NEW.id
       AND po.status IN ('draft', 'approved')
    RETURNING po.id
  )
  INSERT INTO public.payment_order_events (company_id, payment_order_id, event_type, to_status, detail)
  SELECT NEW.company_id, cancelled.id, 'cancelled', 'cancelled',
         jsonb_build_object('reason', 'invoice_' || NEW.status)
    FROM cancelled;

  INSERT INTO public.payment_order_events (company_id, payment_order_id, batch_id, event_type, from_status, detail)
  SELECT po.company_id, po.id, po.batch_id, 'invoice_closed', po.status,
         jsonb_build_object('invoice_status', NEW.status, 'provider_payment_id', po.provider_payment_id)
    FROM public.payment_orders po
   WHERE po.company_id = NEW.company_id
     AND po.supplier_invoice_id = NEW.id
     AND po.status IN ('submitted', 'awaiting_signature', 'awaiting_second_signer', 'accepted');
  RETURN NEW;
END;
$$;
