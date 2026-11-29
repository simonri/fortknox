CREATE FUNCTION public.agent_identities_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.sponsor_user_id IS DISTINCT FROM OLD.sponsor_user_id
     OR NEW.kind IS DISTINCT FROM OLD.kind
     OR NEW.client IS DISTINCT FROM OLD.client
     OR NEW.service_account_id IS DISTINCT FROM OLD.service_account_id
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'agent_identities: sponsor, kind, client and service account are fixed'
      USING ERRCODE = '42501';
  END IF;
  IF OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at THEN
    RAISE EXCEPTION 'agent_identities: a revoked agent identity is final'
      USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END;
$$;
