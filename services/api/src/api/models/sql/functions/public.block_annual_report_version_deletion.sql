CREATE FUNCTION public.block_annual_report_version_deletion() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
     AND current_user = (SELECT pg_get_userbyid(p.proowner) FROM pg_proc p
          WHERE p.oid = 'public.cleanup_sandbox_user(uuid)'::regprocedure)
     AND (SELECT bool_and(cs.is_sandbox IS TRUE) FROM public.company_settings cs
          WHERE cs.company_id = OLD.company_id) IS TRUE THEN
    RETURN OLD;
  END IF;
  RAISE EXCEPTION 'Annual report versions are retained as immutable accounting information (id=%)', OLD.id
    USING ERRCODE = 'check_violation';
END;
$$;
