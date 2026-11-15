CREATE FUNCTION public.guard_sie_execution_metadata() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
      AND current_user = (SELECT pg_get_userbyid(proowner) FROM pg_proc
        WHERE oid = 'public.cleanup_sandbox_user(uuid)'::regprocedure)
      AND (SELECT bool_and(cs.is_sandbox IS TRUE) FROM public.company_settings cs
        WHERE cs.company_id = OLD.company_id) IS TRUE THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SIE execution history cannot be deleted' USING ERRCODE = '23514';
  END IF;
  IF current_user IN ('anon','authenticated','service_role')
     AND (NEW.job_state IS NOT NULL OR (TG_OP = 'UPDATE' AND OLD.job_state IS NOT NULL)) THEN
    RAISE EXCEPTION 'SIE execution metadata requires an authorized RPC' USING ERRCODE = '42501';
  END IF;
  IF TG_OP = 'UPDATE' AND OLD.job_state IN ('completed','undone')
     AND NEW.manifest IS DISTINCT FROM OLD.manifest THEN
    RAISE EXCEPTION 'SIE execution manifest is immutable' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END;
$$;
