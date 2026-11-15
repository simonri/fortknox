CREATE FUNCTION public.revoke_api_key_on_emptied_allowlist() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF EXISTS (SELECT 1 FROM public.companies c WHERE c.id = OLD.company_id) THEN
    RETURN NULL;  -- explicit allowlist edit, company still exists: not ours
  END IF;

  IF EXISTS (
    SELECT 1 FROM public.api_key_companies akc WHERE akc.api_key_id = OLD.api_key_id
  ) THEN
    RETURN NULL;  -- still restricted to the remaining companies
  END IF;

  UPDATE public.api_keys
     SET revoked_at = now()
   WHERE id = OLD.api_key_id
     AND revoked_at IS NULL;

  RETURN NULL;
END;
$$;
