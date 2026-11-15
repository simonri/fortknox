CREATE FUNCTION public.revise_provider_credentials() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF (NEW.access_token,NEW.refresh_token,NEW.token_expires_at,NEW.provider_company_id,NEW.scopes)
    IS DISTINCT FROM (OLD.access_token,OLD.refresh_token,OLD.token_expires_at,OLD.provider_company_id,OLD.scopes) THEN
    NEW.credential_revision:=gen_random_uuid();
  ELSE
    NEW.credential_revision:=OLD.credential_revision;
  END IF;
  RETURN NEW;
END $$;
