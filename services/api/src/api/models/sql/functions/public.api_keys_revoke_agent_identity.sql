CREATE FUNCTION public.api_keys_revoke_agent_identity() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF OLD.revoked_at IS NULL
     AND NEW.revoked_at IS NOT NULL
     AND NEW.agent_identity_id IS NOT NULL THEN
    UPDATE public.agent_identities ai
       SET revoked_at = NEW.revoked_at
     WHERE ai.id = NEW.agent_identity_id
       AND ai.kind = 'api_key'
       AND ai.revoked_at IS NULL
       AND NOT EXISTS (
         SELECT 1
           FROM public.api_keys ak
          WHERE ak.agent_identity_id = ai.id
            AND ak.revoked_at IS NULL
            AND ak.id <> NEW.id
       );
  END IF;
  RETURN NULL;
END;
$$;
