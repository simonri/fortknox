CREATE FUNCTION public.retain_sie_batch_entry() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF OLD.import_batch_id IS NOT NULL THEN
    IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
      AND current_user = (SELECT pg_get_userbyid(proowner) FROM pg_proc
        WHERE oid = 'public.cleanup_sandbox_user(uuid)'::regprocedure)
      AND (SELECT bool_and(cs.is_sandbox IS TRUE) FROM public.company_settings cs
        WHERE cs.company_id = OLD.company_id) IS TRUE THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SIE batch entries cannot be deleted; use batch storno' USING ERRCODE = '55000';
  END IF;
  RETURN OLD;
END;
$$;
