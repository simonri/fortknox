CREATE FUNCTION public.guard_sie_read_lease() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.import_hold IS NOT NULL AND NEW.import_hold IS DISTINCT FROM OLD.import_hold AND EXISTS (
    SELECT 1 FROM public.sie_period_read_leases WHERE company_id = NEW.company_id AND expires_at > clock_timestamp()
  ) THEN RAISE EXCEPTION 'An export or VAT submission is in progress; retry the import' USING ERRCODE = '55000'; END IF;
  RETURN NEW;
END;
$$;
