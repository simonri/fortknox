CREATE FUNCTION public.enforce_tax_assessment_notice_attribution() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF app.current_user_id() IS NOT NULL AND NEW.user_id IS DISTINCT FROM OLD.user_id THEN
    RAISE EXCEPTION 'Tax assessment notice attribution is immutable'
      USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END;
$$;
