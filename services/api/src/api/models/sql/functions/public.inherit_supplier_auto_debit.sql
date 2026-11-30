CREATE FUNCTION public.inherit_supplier_auto_debit() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NOT NEW.auto_debit AND NEW.supplier_id IS NOT NULL THEN
    NEW.auto_debit := coalesce(
      (SELECT s.auto_debit FROM public.suppliers s
        WHERE s.id = NEW.supplier_id AND s.company_id = NEW.company_id),
      false);
  END IF;
  RETURN NEW;
END;
$$;
