CREATE FUNCTION public.guard_supplier_invoice_attest_marker() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF current_user IN ('authenticated', 'anon') THEN
    RAISE EXCEPTION 'Attesten sätts bara när fakturan attesteras (Attestera på fakturan, API:t eller ett godkänt agentförslag).'
      USING ERRCODE = '42501',
            DETAIL = format('supplier invoice %s: approved_at and approved_by are written by the attest service only', NEW.id),
            HINT = 'POST /api/supplier-invoices/{id}/approve, POST /api/v1/companies/{companyId}/supplier-invoices/{id}/approve or gnubok_approve_supplier_invoice.';
  END IF;
  RETURN NEW;
END;
$$;
