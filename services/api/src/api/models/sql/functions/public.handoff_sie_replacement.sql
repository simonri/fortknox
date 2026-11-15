CREATE FUNCTION public.handoff_sie_replacement() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE v_successor uuid;
BEGIN
  IF NEW.job_state = 'undone' AND OLD.job_state IS DISTINCT FROM 'undone' THEN
    SELECT id INTO v_successor FROM public.sie_imports WHERE supersedes_import_id = NEW.id
      AND company_id = NEW.company_id AND job_state = 'queued' FOR UPDATE;
    IF v_successor IS NOT NULL THEN
      UPDATE public.fiscal_periods SET import_hold = v_successor
        WHERE id = NEW.fiscal_period_id AND company_id = NEW.company_id AND import_hold = NEW.id;
      IF NOT FOUND THEN RAISE EXCEPTION 'SIE replacement lost its period hold'; END IF;
    END IF;
  END IF;
  RETURN NEW;
END;
$$;
