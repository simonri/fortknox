CREATE FUNCTION public.oauth_partner_client_secrets_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'oauth_partner_client_secrets: a secret is revoked, never deleted'
      USING ERRCODE = '42501';
  END IF;
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.slug IS DISTINCT FROM OLD.slug
     OR NEW.secret_hash IS DISTINCT FROM OLD.secret_hash
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'oauth_partner_client_secrets: slug, hash and creation time are fixed'
      USING ERRCODE = '42501';
  END IF;
  IF OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at THEN
    RAISE EXCEPTION 'oauth_partner_client_secrets: a revoked secret stays revoked'
      USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END;
$$;
