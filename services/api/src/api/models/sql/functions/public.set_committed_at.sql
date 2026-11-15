CREATE FUNCTION public.set_committed_at() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_jwt_role text;
BEGIN
  IF OLD.status = 'draft' AND NEW.status = 'posted' THEN
    v_jwt_role := coalesce(
      (CASE WHEN app.current_user_id() IS NOT NULL THEN jsonb_build_object('sub', app.current_user_id(), 'role', 'authenticated', 'is_anonymous', false) END) ->> 'role',
      (CASE WHEN app.current_user_id() IS NOT NULL THEN 'authenticated' END),
      ''
    );
    IF NEW.committed_at IS NULL
       OR NOT (v_jwt_role = '' OR v_jwt_role = 'service_role') THEN
      NEW.committed_at := now();
    ELSE
      -- Trusted writer keeps its preset value: durable trace of the override.
      PERFORM public.log_committed_at_override(NEW, v_jwt_role);
    END IF;
  END IF;
  RETURN NEW;
END;
$$;
