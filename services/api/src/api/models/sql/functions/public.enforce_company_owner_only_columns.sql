CREATE FUNCTION public.enforce_company_owner_only_columns() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF app.current_user_id() IS NULL OR pg_trigger_depth() > 1 THEN
    RETURN NEW;
  END IF;

  IF NEW.created_by IS DISTINCT FROM OLD.created_by THEN
    RAISE EXCEPTION 'companies: created_by is immutable' USING ERRCODE = '42501';
  END IF;

  IF NEW.team_id IS DISTINCT FROM OLD.team_id THEN
    IF NOT public.caller_is_company_owner(OLD.id) THEN
      RAISE EXCEPTION 'companies: only the owner can change the team attachment'
        USING ERRCODE = '42501';
    END IF;
    IF NEW.team_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM public.team_members tm WHERE tm.team_id = NEW.team_id AND tm.user_id = app.current_user_id()
    ) THEN
      RAISE EXCEPTION 'companies: cannot attach a company to a team you are not a member of'
        USING ERRCODE = '42501';
    END IF;
  END IF;

  IF (NEW.archived_at IS DISTINCT FROM OLD.archived_at
      OR NEW.archived_by IS DISTINCT FROM OLD.archived_by)
     AND NOT public.caller_is_company_owner(OLD.id) THEN
    RAISE EXCEPTION 'companies: only the owner can archive or restore a company'
      USING ERRCODE = '42501';
  END IF;

  RETURN NEW;
END;
$$;
