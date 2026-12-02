CREATE FUNCTION public.collection_collected_payment_shape_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    IF NEW.company_id <> OLD.company_id OR NEW.case_id <> OLD.case_id OR NEW.invoice_id <> OLD.invoice_id
       OR NEW.provider_payment_ref <> OLD.provider_payment_ref THEN
      RAISE EXCEPTION 'A collected payment keeps its company, case, invoice and provider reference'
        USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM public.collection_cases c
     WHERE c.id = NEW.case_id AND c.company_id = NEW.company_id AND c.invoice_id = NEW.invoice_id
  ) THEN
    RAISE EXCEPTION 'A collected payment must belong to a case of the same company and invoice'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
