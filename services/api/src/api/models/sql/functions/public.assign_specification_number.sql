CREATE FUNCTION public.assign_specification_number() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF NEW.specification_number IS NULL THEN
    SELECT COALESCE(MAX(specification_number), 0) + 1
    INTO NEW.specification_number
    FROM public.employees
    WHERE company_id = NEW.company_id;
  END IF;
  RETURN NEW;
END;
$$;
