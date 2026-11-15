CREATE FUNCTION public.enforce_payment_company_consistency() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
  v_parent_company_id uuid;
BEGIN
  IF TG_TABLE_NAME = 'invoice_payments' THEN
    SELECT company_id INTO v_parent_company_id
    FROM public.invoices
    WHERE id = NEW.invoice_id;

    IF v_parent_company_id IS DISTINCT FROM NEW.company_id THEN
      RAISE EXCEPTION
        'invoice_payments.company_id (%) does not match invoices.company_id (%) for invoice %',
        NEW.company_id, v_parent_company_id, NEW.invoice_id;
    END IF;
  ELSIF TG_TABLE_NAME = 'supplier_invoice_payments' THEN
    SELECT company_id INTO v_parent_company_id
    FROM public.supplier_invoices
    WHERE id = NEW.supplier_invoice_id;

    IF v_parent_company_id IS DISTINCT FROM NEW.company_id THEN
      RAISE EXCEPTION
        'supplier_invoice_payments.company_id (%) does not match supplier_invoices.company_id (%) for supplier invoice %',
        NEW.company_id, v_parent_company_id, NEW.supplier_invoice_id;
    END IF;
  END IF;

  RETURN NEW;
END;
$$;
