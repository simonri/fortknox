CREATE FUNCTION public.block_migration_reset_source_member_insert() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF EXISTS (
    SELECT 1
    FROM public.company_migration_resets
    WHERE source_company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'Cannot add members to an archived migration reset source';
  END IF;

  RETURN NEW;
END;
$$;
