CREATE FUNCTION public.api_keys_set_agent_identity() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_jwt_role text := coalesce(
    (CASE WHEN app.current_user_id() IS NOT NULL THEN jsonb_build_object('sub', app.current_user_id(), 'role', 'authenticated', 'is_anonymous', false) END) ->> 'role',
    ''
  );
  v_identity public.agent_identities;
BEGIN
  IF TG_OP = 'UPDATE' THEN
    -- The one change a session may cause is the foreign key's own SET NULL,
    -- after the identity is gone (a service account deleted with its
    -- company carries its identity with it).
    IF NEW.agent_identity_id IS DISTINCT FROM OLD.agent_identity_id
       AND v_jwt_role IN ('anon', 'authenticated')
       AND NOT (
         NEW.agent_identity_id IS NULL
         AND NOT EXISTS (SELECT 1 FROM public.agent_identities WHERE id = OLD.agent_identity_id)
       ) THEN
      RAISE EXCEPTION 'api_keys: agent_identity_id is set by the database, never from a user session'
        USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
  END IF;

  IF NEW.agent_identity_id IS NOT NULL THEN
    IF v_jwt_role IN ('anon', 'authenticated') THEN
      RAISE EXCEPTION 'api_keys: agent_identity_id is set by the database, never from a user session'
        USING ERRCODE = '42501';
    END IF;
    SELECT * INTO v_identity FROM public.agent_identities WHERE id = NEW.agent_identity_id;
    IF NOT FOUND
       OR v_identity.revoked_at IS NOT NULL
       OR v_identity.sponsor_user_id IS DISTINCT FROM NEW.user_id
       OR v_identity.service_account_id IS DISTINCT FROM NEW.service_account_id THEN
      RAISE EXCEPTION 'api_keys: a key belongs to a live agent identity of its own user'
        USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
  END IF;

  NEW.agent_identity_id := public.agent_identity_for_key(
    NEW.user_id,
    NEW.name,
    NEW.client,
    public.api_key_is_connector(NEW.name, NEW.refresh_token_hash, NEW.service_account_id),
    NEW.service_account_id
  );
  RETURN NEW;
END;
$$;
