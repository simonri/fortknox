CREATE FUNCTION public.dimension_retag_log_immutable() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  -- Sandbox teardown removes the whole demo company; its retag log goes
  -- with it. Transaction-local flag, only set by cleanup_sandbox_user after
  -- its all-rows is_sandbox check, re-verified per row so the flag alone
  -- can never unlock a real company's log. UPDATE stays forbidden.
  IF TG_OP = 'DELETE'
     AND current_setting('gnubok.sandbox_cleanup', true) = 'true'
     AND EXISTS (
       SELECT 1 FROM public.company_settings cs
       WHERE cs.company_id = OLD.company_id AND cs.is_sandbox = true
     ) THEN
    RETURN OLD;
  END IF;
  RAISE EXCEPTION 'dimension_retag_log är oföränderlig — rader kan inte ändras eller tas bort.';
END;
$$;
