CREATE FUNCTION public.service_accounts_agent_identity() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    INSERT INTO public.agent_identities (sponsor_user_id, kind, display_name, service_account_id, revoked_at)
    VALUES (NEW.sponsor_user_id, 'service_account', NEW.name, NEW.id, NEW.revoked_at)
    ON CONFLICT (service_account_id) DO NOTHING;
  ELSIF OLD.revoked_at IS NULL AND NEW.revoked_at IS NOT NULL THEN
    UPDATE public.agent_identities
       SET revoked_at = NEW.revoked_at
     WHERE service_account_id = NEW.id
       AND revoked_at IS NULL;
  END IF;
  RETURN NULL;
END;
$$;
