CREATE FUNCTION public.share_register_settings_setup() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'UPDATE' AND OLD.setup_completed_at IS NOT NULL THEN
    IF NEW.setup_completed_at IS DISTINCT FROM OLD.setup_completed_at
       OR NEW.setup_completed_by IS DISTINCT FROM OLD.setup_completed_by THEN
      RAISE EXCEPTION 'SHARE_REGISTER_SETUP_COMPLETE: the aktiebok is in use; its setup cannot be reopened or completed again'
        USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF NEW.setup_completed_at IS NULL THEN
    NEW.setup_completed_by := NULL;
    RETURN NEW;
  END IF;
  IF NEW.is_avstamningsbolag THEN
    RAISE EXCEPTION 'SHARE_REGISTER_AVSTAMNINGSBOLAG: the central securities depository keeps the aktiebok of an avstämningsbolag'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM public.share_register_replay(NEW.company_id, NULL)) THEN
    RAISE EXCEPTION 'SHARE_REGISTER_EMPTY: the aktiebok holds no shares; enter them before the setup is completed'
      USING ERRCODE = 'check_violation';
  END IF;
  -- The moment is the database's, whatever the row says; a signed-in caller is who did it.
  NEW.setup_completed_at := now();
  IF app.current_user_id() IS NOT NULL THEN
    NEW.setup_completed_by := app.current_user_id();
  END IF;
  RETURN NEW;
END;
$$;
