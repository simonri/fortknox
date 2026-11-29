CREATE FUNCTION public.audit_company_attest_policies() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_user_id uuid := coalesce(app.current_user_id(), NEW.updated_by);
BEGIN
  INSERT INTO public.audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description, actor_type, actor_label)
  VALUES (
    v_user_id, NEW.company_id, TG_OP, TG_TABLE_NAME, NEW.company_id, v_user_id,
    CASE WHEN TG_OP = 'UPDATE' THEN to_jsonb(OLD) END, to_jsonb(NEW),
    CASE WHEN TG_OP = 'INSERT' THEN 'Created attest policy' ELSE 'Updated attest policy' END,
    COALESCE(app.actor_type(), 'user'),
    app.actor_label()
  );
  RETURN NULL;
END;
$$;
