CREATE FUNCTION public.signing_signer_audit() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_withheld constant text[] := ARRAY['token_hash', 'bankid_session_id', 'poll_lease_until', 'updated_at'];
  v_old jsonb;
  v_new jsonb;
  v_row jsonb;
  v_user_id uuid;
BEGIN
  IF current_setting('gnubok.sandbox_cleanup', true) = 'true' THEN
    IF TG_OP = 'DELETE' THEN
      RETURN OLD;
    END IF;
    RETURN NEW;
  END IF;
  IF TG_OP <> 'INSERT' THEN
    v_old := to_jsonb(OLD) - v_withheld;
  END IF;
  IF TG_OP <> 'DELETE' THEN
    v_new := to_jsonb(NEW) - v_withheld;
  END IF;
  IF TG_OP = 'UPDATE' AND v_old = v_new THEN
    RETURN NEW;
  END IF;
  v_row := coalesce(v_new, v_old);
  v_user_id := coalesce((v_row->>'user_id')::uuid, app.current_user_id());
  INSERT INTO public.audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description, actor_type, actor_label)
  VALUES (
    v_user_id, (v_row->>'company_id')::uuid, TG_OP, TG_TABLE_NAME, (v_row->>'id')::uuid, v_user_id, v_old, v_new,
    CASE TG_OP WHEN 'INSERT' THEN 'Created ' WHEN 'UPDATE' THEN 'Updated ' ELSE 'Deleted ' END || TG_TABLE_NAME || ' record',
    coalesce(app.actor_type(), 'user'),
    app.actor_label()
  );
  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  RETURN NEW;
END;
$$;
