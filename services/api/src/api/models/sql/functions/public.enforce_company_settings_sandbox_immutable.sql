CREATE FUNCTION public.enforce_company_settings_sandbox_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_claims jsonb;
  v_role text;
BEGIN
  IF TG_OP = 'UPDATE' THEN
    IF NEW.is_sandbox IS DISTINCT FROM OLD.is_sandbox THEN
      RAISE EXCEPTION 'company_settings.is_sandbox is write-once: it is set at company creation and cannot be changed';
    END IF;
    RETURN NEW;
  END IF;

  -- INSERT
  IF NEW.is_sandbox = true THEN
    v_claims := (CASE WHEN app.current_user_id() IS NOT NULL THEN jsonb_build_object('sub', app.current_user_id(), 'role', 'authenticated', 'is_anonymous', false) END);
    v_role := coalesce(
      (CASE WHEN app.current_user_id() IS NOT NULL THEN 'authenticated' END),
      v_claims->>'role'
    );
    -- Any PostgREST context at all (claims json or a per-claim role) must
    -- prove itself; a claims blob without a role claim is still not a
    -- direct database session.
    IF (v_claims IS NOT NULL OR v_role IS NOT NULL)
       AND coalesce(v_role, '') <> 'service_role'
       AND coalesce((v_claims->>'is_anonymous')::boolean, false) = false THEN
      RAISE EXCEPTION 'company_settings.is_sandbox = true can only be created for anonymous sandbox users';
    END IF;
  END IF;
  RETURN NEW;
END;
$$;
