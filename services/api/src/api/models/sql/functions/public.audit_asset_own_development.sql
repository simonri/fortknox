CREATE FUNCTION public.audit_asset_own_development() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  -- The signed-in user; for a service-role caller, the user
  -- set_asset_own_development was told acts; else the asset's creator, as
  -- write_audit_log records.
  v_user uuid := coalesce(
    app.current_user_id(),
    app.current_user_id(),
    NEW.user_id
  );
BEGIN
  INSERT INTO public.audit_log (
    user_id, company_id, action, table_name, record_id, actor_id,
    old_state, new_state, description, actor_type, actor_label
  ) VALUES (
    v_user,
    NEW.company_id,
    'UPDATE',
    'assets',
    NEW.id,
    v_user,
    jsonb_build_object('own_development', OLD.own_development, 'bas_asset_account', OLD.bas_asset_account),
    jsonb_build_object('own_development', NEW.own_development, 'bas_asset_account', NEW.bas_asset_account),
    CASE WHEN NEW.own_development
      THEN 'Asset marked as own development (K3 18.7; the fond för utvecklingsutgifter follows it)'
      ELSE 'Asset no longer marked as own development'
    END,
    coalesce(app.actor_type(), 'user'),
    app.actor_label()
  );
  RETURN NEW;
END;
$$;
