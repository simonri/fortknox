CREATE FUNCTION public.audit_service_accounts() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_user_id uuid;
  v_desc    text;
BEGIN
  IF TG_OP = 'INSERT' THEN
    v_user_id := NEW.created_by;
    v_desc := 'Created service account "' || NEW.name || '"';
  ELSE
    v_user_id := coalesce(NEW.revoked_by, app.current_user_id());
    v_desc := 'Revoked service account "' || NEW.name || '"';
  END IF;

  INSERT INTO public.audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description, actor_type, actor_label)
  VALUES (
    v_user_id, NEW.company_id, TG_OP, TG_TABLE_NAME, NEW.id, v_user_id,
    CASE WHEN TG_OP = 'UPDATE' THEN to_jsonb(OLD) END, to_jsonb(NEW), v_desc,
    COALESCE(app.actor_type(), 'user'),
    app.actor_label()
  );
  RETURN NULL;
END;
$$;
