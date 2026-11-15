CREATE FUNCTION public.mark_company_pays_salaries_on_booked_run() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  UPDATE public.company_settings
  SET pays_salaries = true,
      employer_registered = COALESCE(employer_registered, true)
  WHERE company_id = NEW.company_id
    AND (pays_salaries = false OR employer_registered IS NULL);
  RETURN NEW;
END;
$$;
