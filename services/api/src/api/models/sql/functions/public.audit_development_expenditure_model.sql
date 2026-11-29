CREATE FUNCTION public.audit_development_expenditure_model() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  -- The signed-in user; for a service-role caller, the user
  -- set_development_expenditure_model was told acts.
  v_user uuid := coalesce(app.current_user_id(), app.current_user_id());
BEGIN
  INSERT INTO public.audit_log (
    user_id, company_id, action, table_name, record_id, actor_id,
    old_state, new_state, description, actor_type, actor_label
  ) VALUES (
    v_user,
    NEW.id,
    'UPDATE',
    'companies',
    NEW.id,
    v_user,
    jsonb_build_object('development_expenditure_model', OLD.development_expenditure_model),
    jsonb_build_object('development_expenditure_model', NEW.development_expenditure_model),
    'Model for internally generated intangible assets changed (K3 18.7)',
    coalesce(app.actor_type(), 'user'),
    app.actor_label()
  );
  RETURN NEW;
END;
$$;
