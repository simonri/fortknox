CREATE FUNCTION public.audit_log_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  -- Sandbox teardown may delete audit rows, but only rows whose company is
  -- provably a sandbox: the per-row re-check means a set flag alone can
  -- never unlock real companies' audit trail. UPDATE stays forbidden even
  -- during teardown. Rows must be purged while the company_settings row
  -- still exists (cleanup_sandbox_user does this before public.users).
  IF TG_OP = 'DELETE'
     AND current_setting('gnubok.sandbox_cleanup', true) = 'true'
     AND OLD.company_id IS NOT NULL
     AND EXISTS (
       SELECT 1 FROM public.company_settings cs
       WHERE cs.company_id = OLD.company_id AND cs.is_sandbox = true
     ) THEN
    RETURN OLD;
  END IF;

  RAISE EXCEPTION 'Audit log entries cannot be modified or deleted';
END;
$$;
