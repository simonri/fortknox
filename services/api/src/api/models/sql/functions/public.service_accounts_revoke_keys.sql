CREATE FUNCTION public.service_accounts_revoke_keys() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF OLD.revoked_at IS NULL AND NEW.revoked_at IS NOT NULL THEN
    UPDATE public.api_keys
       SET revoked_at = NEW.revoked_at
     WHERE service_account_id = NEW.id
       AND revoked_at IS NULL;
  END IF;
  RETURN NULL;
END;
$$;
