CREATE FUNCTION public.service_accounts_guard() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.revoked_at IS NOT NULL OR NEW.revoked_by IS NOT NULL THEN
      RAISE EXCEPTION 'service_accounts: a new service account cannot be revoked'
        USING ERRCODE = '23514';
    END IF;
    IF NOT EXISTS (
      SELECT 1
      FROM public.company_members cm
      JOIN public.companies c ON c.id = cm.company_id AND c.archived_at IS NULL
      WHERE cm.company_id = NEW.company_id
        AND cm.user_id = NEW.sponsor_user_id
        AND cm.role IN ('owner', 'admin')
    ) THEN
      RAISE EXCEPTION 'SERVICE_ACCOUNT_SPONSOR_INVALID: the sponsor must be an owner or admin member of the company'
        USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
  END IF;

  IF OLD.revoked_at IS NOT NULL THEN
    RAISE EXCEPTION 'service_accounts: a revoked service account is final'
      USING ERRCODE = '42501';
  END IF;
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.company_id IS DISTINCT FROM OLD.company_id
     OR NEW.name IS DISTINCT FROM OLD.name
     OR NEW.sponsor_user_id IS DISTINCT FROM OLD.sponsor_user_id
     OR NEW.created_by IS DISTINCT FROM OLD.created_by
     OR NEW.created_at IS DISTINCT FROM OLD.created_at
     OR NEW.revoked_at IS NULL THEN
    RAISE EXCEPTION 'service_accounts: the only change a service account takes is its revocation'
      USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END;
$$;
