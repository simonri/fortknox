CREATE FUNCTION public.block_contradictory_invoice_denorm() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
  conflicting_invoice_id UUID;
  conflicting_supplier_invoice_id UUID;
BEGIN
  -- transactions.invoice_id must not contradict the invoice_payments table.
  IF NEW.invoice_id IS NOT NULL THEN
    SELECT ip.invoice_id INTO conflicting_invoice_id
    FROM public.invoice_payments ip
    WHERE ip.transaction_id = NEW.id
      AND ip.invoice_id <> NEW.invoice_id
    LIMIT 1;
    IF conflicting_invoice_id IS NOT NULL THEN
      RAISE EXCEPTION
        'transactions.invoice_id=% contradicts invoice_payments(invoice_id=%) for tx %',
        NEW.invoice_id, conflicting_invoice_id, NEW.id
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;

  -- Same for supplier_invoice_id.
  IF NEW.supplier_invoice_id IS NOT NULL THEN
    SELECT sip.supplier_invoice_id INTO conflicting_supplier_invoice_id
    FROM public.supplier_invoice_payments sip
    WHERE sip.transaction_id = NEW.id
      AND sip.supplier_invoice_id <> NEW.supplier_invoice_id
    LIMIT 1;
    IF conflicting_supplier_invoice_id IS NOT NULL THEN
      RAISE EXCEPTION
        'transactions.supplier_invoice_id=% contradicts supplier_invoice_payments(supplier_invoice_id=%) for tx %',
        NEW.supplier_invoice_id, conflicting_supplier_invoice_id, NEW.id
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;

  RETURN NEW;
END;
$$;
