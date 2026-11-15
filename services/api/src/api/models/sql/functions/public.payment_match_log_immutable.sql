CREATE FUNCTION public.payment_match_log_immutable() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  -- Sandbox teardown removes the whole demo tenant; its match log goes with
  -- it. Two accepted row shapes: a company_id that provably belongs to a
  -- sandbox company, or a NULL company_id whose user is provably a sandbox
  -- user. The second branch is the whole point of splitting this off
  -- audit_log_immutable(), and it only works while the company_settings row
  -- still exists, which is why cleanup_sandbox_user deletes these rows
  -- explicitly rather than letting the public.users cascade reach them.
  -- UPDATE stays forbidden even during teardown.
  IF TG_OP = 'DELETE'
     AND current_setting('gnubok.sandbox_cleanup', true) = 'true'
     AND (
       (OLD.company_id IS NOT NULL AND EXISTS (
          SELECT 1 FROM public.company_settings cs
          WHERE cs.company_id = OLD.company_id AND cs.is_sandbox = true
        ))
       OR
       (OLD.company_id IS NULL AND EXISTS (
          SELECT 1 FROM public.company_settings cs
          WHERE cs.user_id = OLD.user_id AND cs.is_sandbox = true
        ))
     ) THEN
    RETURN OLD;
  END IF;

  -- Same wording as audit_log_immutable(): app/api/transactions/[id]/route.ts
  -- matches this text to turn the cascade refusal into a Swedish 409.
  RAISE EXCEPTION 'Audit log entries cannot be modified or deleted';
END;
$$;
