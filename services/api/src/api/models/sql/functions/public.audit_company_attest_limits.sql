CREATE FUNCTION public.audit_company_attest_limits() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_row public.company_attest_limits := CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
  v_user_id uuid := coalesce(
    app.current_user_id(),
    nullif(current_setting('gnubok.attest_limit_actor', true), '')::uuid,
    v_row.updated_by
  );
BEGIN
  -- Sandbox teardown deletes the company itself (see write_audit_log), and
  -- a row that goes with its company has no company left to log against.
  IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
     OR (TG_OP = 'DELETE' AND NOT EXISTS (SELECT 1 FROM public.companies c WHERE c.id = OLD.company_id)) THEN
    RETURN NULL;
  END IF;
  INSERT INTO public.audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description, actor_type, actor_label)
  VALUES (
    v_user_id, v_row.company_id, TG_OP, TG_TABLE_NAME, v_row.id, v_user_id,
    CASE WHEN TG_OP <> 'INSERT' THEN to_jsonb(OLD) END,
    CASE WHEN TG_OP <> 'DELETE' THEN to_jsonb(NEW) END,
    CASE TG_OP WHEN 'INSERT' THEN 'Set attest limit' WHEN 'UPDATE' THEN 'Changed attest limit' ELSE 'Removed attest limit' END,
    COALESCE(app.actor_type(), 'user'),
    app.actor_label()
  );
  RETURN NULL;
END;
$$;
