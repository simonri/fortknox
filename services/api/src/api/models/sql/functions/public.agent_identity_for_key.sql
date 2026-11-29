CREATE FUNCTION public.agent_identity_for_key(p_user_id uuid, p_name text, p_client text, p_is_connector boolean, p_service_account_id uuid) RETURNS uuid
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_id uuid;
  v_account public.service_accounts;
BEGIN
  IF p_service_account_id IS NOT NULL THEN
    SELECT ai.id INTO v_id
      FROM public.agent_identities ai
     WHERE ai.service_account_id = p_service_account_id;
    IF v_id IS NOT NULL THEN
      RETURN v_id;
    END IF;

    SELECT * INTO v_account FROM public.service_accounts WHERE id = p_service_account_id;
    IF NOT FOUND THEN
      RETURN NULL;  -- the key's own foreign key refuses it
    END IF;

    INSERT INTO public.agent_identities (sponsor_user_id, kind, display_name, service_account_id, revoked_at)
    VALUES (v_account.sponsor_user_id, 'service_account', v_account.name, v_account.id, v_account.revoked_at)
    ON CONFLICT (service_account_id) DO NOTHING
    RETURNING id INTO v_id;
    IF v_id IS NULL THEN
      SELECT ai.id INTO v_id
        FROM public.agent_identities ai
       WHERE ai.service_account_id = p_service_account_id;
    END IF;
    RETURN v_id;
  END IF;

  IF p_is_connector THEN
    SELECT ai.id INTO v_id
      FROM public.agent_identities ai
     WHERE ai.kind = 'connector'
       AND ai.revoked_at IS NULL
       AND ai.sponsor_user_id = p_user_id
       AND coalesce(ai.client, '') = coalesce(p_client, '');
    IF v_id IS NOT NULL THEN
      RETURN v_id;
    END IF;

    INSERT INTO public.agent_identities (sponsor_user_id, kind, client, display_name)
    VALUES (p_user_id, 'connector', p_client, public.agent_identity_connector_name(p_client))
    ON CONFLICT (sponsor_user_id, (coalesce(client, '')))
      WHERE kind = 'connector' AND revoked_at IS NULL
      DO NOTHING
    RETURNING id INTO v_id;
    IF v_id IS NULL THEN
      SELECT ai.id INTO v_id
        FROM public.agent_identities ai
       WHERE ai.kind = 'connector'
         AND ai.revoked_at IS NULL
         AND ai.sponsor_user_id = p_user_id
         AND coalesce(ai.client, '') = coalesce(p_client, '');
    END IF;
    RETURN v_id;
  END IF;

  INSERT INTO public.agent_identities (sponsor_user_id, kind, client, display_name)
  VALUES (p_user_id, 'api_key', p_client, coalesce(nullif(btrim(p_name), ''), 'API-nyckel'))
  RETURNING id INTO v_id;
  RETURN v_id;
END;
$$;
