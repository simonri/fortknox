CREATE FUNCTION public.sync_company_name_from_settings() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
  IF NEW.company_name IS NULL OR btrim(NEW.company_name) = '' THEN
    RETURN NEW;
  END IF;

  UPDATE public.companies
  SET name = NEW.company_name
  WHERE id = NEW.company_id
    AND name IS DISTINCT FROM NEW.company_name;

  RETURN NEW;
END;
$$;
