CREATE FUNCTION public.protect_migration_reset_source_archive() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF EXISTS (
    SELECT 1
    FROM public.company_migration_resets
    WHERE source_company_id = OLD.id
  ) THEN
    RAISE EXCEPTION 'Migration reset source archive markers are immutable';
  END IF;
  RETURN NEW;
END;
$$;
