CREATE FUNCTION public.api_keys_guard_jwt_writes() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_jwt_role text := coalesce(
    (CASE WHEN app.current_user_id() IS NOT NULL THEN jsonb_build_object('sub', app.current_user_id(), 'role', 'authenticated', 'is_anonymous', false) END) ->> 'role',
    ''
  );
BEGIN
  -- service_role, pg_cron, migrations and the pg-real harness carry no
  -- end-user role claim: nothing to enforce.
  IF v_jwt_role NOT IN ('anon', 'authenticated') THEN
    RETURN NEW;
  END IF;

  IF TG_OP = 'INSERT' THEN
    IF NEW.user_id IS DISTINCT FROM app.current_user_id() THEN
      RAISE EXCEPTION 'api_keys: user_id must be the calling user'
        USING ERRCODE = '42501';
    END IF;
    IF NEW.refresh_token_hash IS NOT NULL
       OR NEW.previous_key_hash IS NOT NULL
       OR NEW.previous_refresh_token_hash IS NOT NULL THEN
      RAISE EXCEPTION 'api_keys: refresh-token material is set only by the OAuth token endpoint'
        USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
  END IF;

  IF NEW.user_id IS DISTINCT FROM OLD.user_id
     OR NEW.company_id IS DISTINCT FROM OLD.company_id
     OR NEW.key_hash IS DISTINCT FROM OLD.key_hash
     OR NEW.key_prefix IS DISTINCT FROM OLD.key_prefix
     OR NEW.mode IS DISTINCT FROM OLD.mode
     OR NEW.refresh_token_hash IS DISTINCT FROM OLD.refresh_token_hash
     OR NEW.previous_key_hash IS DISTINCT FROM OLD.previous_key_hash
     OR NEW.previous_key_expires_at IS DISTINCT FROM OLD.previous_key_expires_at
     OR NEW.previous_refresh_token_hash IS DISTINCT FROM OLD.previous_refresh_token_hash
     OR NEW.previous_refresh_expires_at IS DISTINCT FROM OLD.previous_refresh_expires_at THEN
    RAISE EXCEPTION 'api_keys: identity and credential columns are immutable from a user session'
      USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END;
$$;
