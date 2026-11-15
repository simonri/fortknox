CREATE FUNCTION public.guard_sie_repair_item() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP = 'DELETE' AND current_setting('gnubok.sandbox_cleanup', true) = 'true'
      AND current_user = (SELECT pg_get_userbyid(proowner) FROM pg_proc
        WHERE oid = 'public.cleanup_sandbox_user(uuid)'::regprocedure)
      AND (SELECT bool_and(cs.is_sandbox IS TRUE) FROM public.company_settings cs
        WHERE cs.company_id = OLD.company_id) IS TRUE THEN RETURN OLD; END IF;
  IF TG_OP='DELETE' OR current_user IN ('anon','authenticated','service_role') THEN
    RAISE EXCEPTION 'SIE repair scope is immutable' USING ERRCODE='42501';
  END IF;
  IF TG_OP='UPDATE' AND ((to_jsonb(NEW)-'reversal_id'-'cancelled_at'-'updated_at') IS DISTINCT FROM
    (to_jsonb(OLD)-'reversal_id'-'cancelled_at'-'updated_at') OR OLD.reversal_id IS NOT NULL OR OLD.cancelled_at IS NOT NULL) THEN
    RAISE EXCEPTION 'SIE repair receipt is immutable' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
END;
$$;
