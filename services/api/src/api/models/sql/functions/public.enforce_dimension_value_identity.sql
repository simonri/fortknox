CREATE FUNCTION public.enforce_dimension_value_identity() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.code IS DISTINCT FROM OLD.code THEN
    RAISE EXCEPTION 'Koden på ett dimensionsvärde kan inte ändras (rader är taggade med koden): skapa ett nytt värde och arkivera det gamla.';
  END IF;
  IF NEW.dimension_id IS DISTINCT FROM OLD.dimension_id
     OR NEW.company_id IS DISTINCT FROM OLD.company_id THEN
    RAISE EXCEPTION 'Ett dimensionsvärde kan inte flyttas till en annan dimension eller ett annat företag.';
  END IF;
  RETURN NEW;
END;
$$;
