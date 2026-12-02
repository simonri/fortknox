CREATE FUNCTION public.collection_payment_forward_shape_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'UPDATE'
     AND NEW.company_id = OLD.company_id
     AND NEW.case_id = OLD.case_id
     AND NEW.kind = OLD.kind
     AND NEW.invoice_payment_id IS NOT DISTINCT FROM OLD.invoice_payment_id
     AND NEW.credit_invoice_id IS NOT DISTINCT FROM OLD.credit_invoice_id THEN
    RETURN NEW;
  END IF;
  IF TG_OP = 'UPDATE' THEN
    RAISE EXCEPTION 'A collection payment forward keeps its company, case and subject'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM public.collection_cases c WHERE c.id = NEW.case_id AND c.company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'A collection payment forward belongs to its case''s company'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.kind = 'credit_note' AND NOT EXISTS (
    SELECT 1 FROM public.invoices cn
      JOIN public.collection_cases c ON c.id = NEW.case_id
     WHERE cn.id = NEW.credit_invoice_id
       AND cn.company_id = NEW.company_id
       AND cn.credited_invoice_id = c.invoice_id
  ) THEN
    RAISE EXCEPTION 'A forwarded credit note credits the case''s invoice'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
