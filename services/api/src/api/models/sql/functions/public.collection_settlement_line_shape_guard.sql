CREATE FUNCTION public.collection_settlement_line_shape_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    IF NEW.company_id <> OLD.company_id OR NEW.settlement_id <> OLD.settlement_id OR NEW.position <> OLD.position
       OR NEW.kind <> OLD.kind OR NEW.amount <> OLD.amount OR NEW.tax_amount <> OLD.tax_amount THEN
      RAISE EXCEPTION 'A settlement line keeps its settlement, position, kind and amounts'
        USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM public.collection_settlements s WHERE s.id = NEW.settlement_id AND s.company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'A settlement line must belong to a settlement of the same company'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.case_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM public.collection_cases c WHERE c.id = NEW.case_id AND c.company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'A settlement line can only name a case of the same company'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.invoice_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM public.invoices i WHERE i.id = NEW.invoice_id AND i.company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'A settlement line can only name an invoice of the same company'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
