CREATE FUNCTION public.freeze_company_skill_kind() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $$
BEGIN
  IF current_user = 'authenticated' AND OLD.share_status <> 'private' AND NEW.kind IS DISTINCT FROM OLD.kind THEN
    RAISE EXCEPTION 'Submitted content is frozen for review' USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END;
$$;
