CREATE FUNCTION public.audit_collection_connection() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_actor uuid;
BEGIN
  IF current_setting('gnubok.sandbox_cleanup', true) = 'true' THEN
    RETURN NULL;
  END IF;
  v_actor := CASE WHEN TG_OP = 'DELETE' THEN NULL ELSE NEW.user_id END;
  INSERT INTO public.audit_log
    (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description, actor_type, actor_label)
  VALUES (
    v_actor,
    CASE WHEN TG_OP = 'DELETE' THEN OLD.company_id ELSE NEW.company_id END,
    TG_OP,
    TG_TABLE_NAME,
    CASE WHEN TG_OP = 'DELETE' THEN OLD.id ELSE NEW.id END,
    v_actor,
    CASE WHEN TG_OP = 'INSERT' THEN NULL ELSE to_jsonb(OLD) END,
    CASE WHEN TG_OP = 'DELETE' THEN NULL ELSE to_jsonb(NEW) END,
    CASE TG_OP WHEN 'INSERT' THEN 'Created' WHEN 'UPDATE' THEN 'Updated' ELSE 'Deleted' END
      || ' ' || TG_TABLE_NAME || ' record',
    COALESCE(app.actor_type(), CASE WHEN v_actor IS NULL THEN 'system' ELSE 'user' END),
    app.actor_label()
  );
  RETURN NULL;
END;
$$;
