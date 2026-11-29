CREATE FUNCTION public.beneficial_owner_assessments_append_only() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'DELETE'
     AND (pg_trigger_depth() > 1 OR current_setting('gnubok.allow_delete', true) = 'true') THEN
    RETURN OLD;
  END IF;
  RAISE EXCEPTION 'BENEFICIAL_OWNER_APPEND_ONLY: an assessment is kept as made (% refused)', TG_OP
    USING ERRCODE = 'check_violation';
END;
$$;
