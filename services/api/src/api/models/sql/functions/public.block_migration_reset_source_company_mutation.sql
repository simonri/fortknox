CREATE FUNCTION public.block_migration_reset_source_company_mutation() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF EXISTS (
    SELECT 1
    FROM public.company_migration_resets
    WHERE source_company_id = OLD.id
  ) THEN
    RAISE EXCEPTION 'Archived migration reset source company is immutable';
  END IF;
  RETURN NEW;
END;
$$;
