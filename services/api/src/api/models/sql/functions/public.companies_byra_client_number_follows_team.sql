CREATE FUNCTION public.companies_byra_client_number_follows_team() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  -- Only a value carried over from the old team is cleared; a number written
  -- in the same statement as the move belongs to the new team.
  IF NEW.byra_client_number IS NOT DISTINCT FROM OLD.byra_client_number THEN
    NEW.byra_client_number := NULL;
  END IF;
  RETURN NEW;
END;
$$;
