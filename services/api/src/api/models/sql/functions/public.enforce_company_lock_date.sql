CREATE FUNCTION public.enforce_company_lock_date() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
  lock_date date;
BEGIN
  SELECT bookkeeping_locked_through INTO lock_date
  FROM public.company_settings
  WHERE company_id = NEW.company_id;

  IF lock_date IS NOT NULL AND NEW.entry_date <= lock_date THEN
    RAISE EXCEPTION 'Bokföringen är låst t.o.m. %. Kan inte skapa verifikation med datum %.',
      lock_date, NEW.entry_date;
  END IF;

  RETURN NEW;
END;
$$;
