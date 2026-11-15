CREATE FUNCTION public.guard_sie_period_hold() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.import_hold IS NOT NULL AND current_user IN ('anon','authenticated','service_role') THEN
      RAISE EXCEPTION 'SIE import hold requires an authorized RPC' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
  END IF;

  IF NEW.import_hold IS DISTINCT FROM OLD.import_hold AND current_user IN ('anon','authenticated','service_role') THEN
    RAISE EXCEPTION 'SIE import hold requires an authorized RPC' USING ERRCODE = '42501';
  END IF;
  IF OLD.import_hold IS NOT NULL AND (
      (NEW.is_closed AND NOT coalesce(OLD.is_closed, false)) OR
      (NEW.locked_at IS NOT NULL AND OLD.locked_at IS NULL) OR
      NEW.closing_entry_id IS DISTINCT FROM OLD.closing_entry_id) THEN
    RAISE EXCEPTION 'SIE import is unfinished: resume or undo it before closing' USING ERRCODE = '55000';
  END IF;
  RETURN NEW;
END;
$$;
