CREATE FUNCTION public.audit_cash_account_routing() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_user_id uuid := app.current_user_id();
BEGIN
  -- Same teardown guard as write_audit_log() (20260807130000).
  IF current_setting('gnubok.sandbox_cleanup', true) = 'true' THEN
    RETURN NEW;
  END IF;

  INSERT INTO public.audit_log (
    user_id, company_id, action, table_name, record_id, actor_id,
    old_state, new_state, description, actor_type, actor_label
  )
  VALUES (
    v_user_id, NEW.company_id, 'UPDATE', TG_TABLE_NAME, NEW.id, v_user_id,
    to_jsonb(OLD), to_jsonb(NEW), 'Updated cash_accounts record',
    COALESCE(
      app.actor_type(),
      CASE WHEN v_user_id IS NULL THEN 'system' ELSE 'user' END
    ),
    app.actor_label()
  );
  RETURN NEW;
END;
$$;
