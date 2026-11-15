CREATE FUNCTION public.arkiv_findings_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  -- PostgREST and the tests run a member as the authenticated role; the service role and migrations are not members.
  IF current_user IN ('authenticated', 'anon') THEN
    IF NEW.company_id IS DISTINCT FROM OLD.company_id
       OR NEW.kind IS DISTINCT FROM OLD.kind
       OR NEW.key IS DISTINCT FROM OLD.key
       OR NEW.severity IS DISTINCT FROM OLD.severity
       OR NEW.subject_kind IS DISTINCT FROM OLD.subject_kind
       OR NEW.subject_id IS DISTINCT FROM OLD.subject_id
       OR NEW.detail IS DISTINCT FROM OLD.detail
       OR NEW.first_seen_at IS DISTINCT FROM OLD.first_seen_at
       OR NEW.last_seen_at IS DISTINCT FROM OLD.last_seen_at THEN
      RAISE EXCEPTION 'arkiv_findings: a member may only close a finding' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.status <> 'open' THEN
      RAISE EXCEPTION 'arkiv_findings: the finding is already closed' USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.status = 'open' OR NEW.resolution IS NULL OR NEW.resolution NOT IN ('applied', 'dismissed') THEN
      RAISE EXCEPTION 'arkiv_findings: closing needs a resolution of applied or dismissed' USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END;
$$;
