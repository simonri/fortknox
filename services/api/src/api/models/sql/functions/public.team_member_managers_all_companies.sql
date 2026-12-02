CREATE FUNCTION public.team_member_managers_all_companies() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.role IN ('owner', 'admin') THEN
    NEW.all_companies := true;
  END IF;
  RETURN NEW;
END;
$$;
