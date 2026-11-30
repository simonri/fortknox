CREATE FUNCTION public.guard_company_sending_domain_tenant_write() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'public'
    AS $$
DECLARE
  v_claims jsonb;
  v_role text;
BEGIN
  v_claims := (CASE WHEN app.current_user_id() IS NOT NULL THEN jsonb_build_object('sub', app.current_user_id(), 'role', 'authenticated', 'is_anonymous', false) END);
  v_role := coalesce(
    (CASE WHEN app.current_user_id() IS NOT NULL THEN 'authenticated' END),
    v_claims->>'role'
  );

  -- Trusted: service role, or no PostgREST context at all.
  IF coalesce(v_role, '') = 'service_role'
     OR (v_claims IS NULL AND v_role IS NULL) THEN
    RETURN NEW;
  END IF;

  IF TG_OP = 'INSERT' THEN
    IF NEW.status <> 'pending'
       OR NEW.resend_domain_id IS NOT NULL
       OR NEW.dns_records IS NOT NULL
       OR NEW.verified_at IS NOT NULL
       OR NEW.last_checked_at IS NOT NULL THEN
      RAISE EXCEPTION 'company_sending_domains: a tenant claim starts as pending; verification state is written by the server'
        USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
  END IF;

  -- UPDATE
  -- The one company_id change a tenant request may carry: the migration
  -- reset moving the row from its archived source to the replacement that
  -- company_migration_resets records (tenants cannot write that table), with
  -- domain and verification state unchanged.
  IF NEW.company_id IS DISTINCT FROM OLD.company_id
     AND NEW.domain IS NOT DISTINCT FROM OLD.domain
     AND NEW.status IS NOT DISTINCT FROM OLD.status
     AND NEW.resend_domain_id IS NOT DISTINCT FROM OLD.resend_domain_id
     AND NEW.dns_records IS NOT DISTINCT FROM OLD.dns_records
     AND NEW.verified_at IS NOT DISTINCT FROM OLD.verified_at
     AND NEW.last_checked_at IS NOT DISTINCT FROM OLD.last_checked_at
     AND EXISTS (
       SELECT 1
       FROM public.company_migration_resets r
       WHERE r.source_company_id = OLD.company_id
         AND r.replacement_company_id = NEW.company_id
     ) THEN
    RETURN NEW;
  END IF;

  IF NEW.company_id IS DISTINCT FROM OLD.company_id
     OR NEW.domain IS DISTINCT FROM OLD.domain
     OR NEW.status IS DISTINCT FROM OLD.status
     OR NEW.resend_domain_id IS DISTINCT FROM OLD.resend_domain_id
     OR NEW.dns_records IS DISTINCT FROM OLD.dns_records
     OR NEW.verified_at IS DISTINCT FROM OLD.verified_at
     OR NEW.last_checked_at IS DISTINCT FROM OLD.last_checked_at THEN
    RAISE EXCEPTION 'company_sending_domains: domain and verification state are server-managed; tenants may only change sender_local_part, sender_name and enabled'
      USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END;
$$;
