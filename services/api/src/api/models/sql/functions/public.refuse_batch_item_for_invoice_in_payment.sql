CREATE FUNCTION public.refuse_batch_item_for_invoice_in_payment() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF EXISTS (
    SELECT 1
      FROM public.payment_orders po
     WHERE po.supplier_invoice_id = NEW.supplier_invoice_id
       AND po.company_id = NEW.company_id
       AND (po.status IN ('draft', 'approved', 'submitted', 'awaiting_signature',
                          'awaiting_second_signer', 'accepted')
            OR (po.status = 'executed' AND po.supplier_invoice_payment_id IS NULL))
  ) THEN
    RAISE EXCEPTION 'supplier invoice % already has an open bank payment', NEW.supplier_invoice_id
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
