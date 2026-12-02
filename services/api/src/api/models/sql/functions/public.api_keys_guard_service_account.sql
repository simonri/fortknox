CREATE FUNCTION public.api_keys_guard_service_account() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_jwt_role text := coalesce(
    (CASE WHEN app.current_user_id() IS NOT NULL THEN jsonb_build_object('sub', app.current_user_id(), 'role', 'authenticated', 'is_anonymous', false) END) ->> 'role',
    ''
  );
  v_account public.service_accounts;
BEGIN
  IF TG_OP = 'UPDATE' THEN
    IF NEW.service_account_id IS DISTINCT FROM OLD.service_account_id THEN
      RAISE EXCEPTION 'api_keys: service_account_id is fixed when the key is minted'
        USING ERRCODE = '42501';
    END IF;
    IF NEW.service_account_id IS NOT NULL
       AND (NEW.user_id IS DISTINCT FROM OLD.user_id OR NEW.company_id IS DISTINCT FROM OLD.company_id) THEN
      RAISE EXCEPTION 'api_keys: a service-account key keeps its sponsor and company'
        USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
  END IF;

  IF NEW.service_account_id IS NULL THEN
    RETURN NEW;
  END IF;

  IF v_jwt_role IN ('anon', 'authenticated') THEN
    RAISE EXCEPTION 'api_keys: service-account keys are minted only through the service-account API'
      USING ERRCODE = '42501';
  END IF;

  SELECT * INTO v_account FROM public.service_accounts WHERE id = NEW.service_account_id;
  IF NOT FOUND OR v_account.revoked_at IS NOT NULL THEN
    RAISE EXCEPTION 'api_keys: the service account is unknown or revoked'
      USING ERRCODE = '42501';
  END IF;
  IF NEW.user_id IS DISTINCT FROM v_account.sponsor_user_id
     OR NEW.company_id IS DISTINCT FROM v_account.company_id THEN
    RAISE EXCEPTION 'api_keys: a service-account key belongs to its sponsor and its company'
      USING ERRCODE = '42501';
  END IF;
  IF NEW.refresh_token_hash IS NOT NULL THEN
    RAISE EXCEPTION 'api_keys: a service-account key is never an OAuth connection'
      USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END;
$$;
