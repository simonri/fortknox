CREATE FUNCTION public.guard_bank_configuration_writer() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
DECLARE v_company uuid;
BEGIN
  IF TG_OP = 'UPDATE' AND TG_TABLE_NAME = 'bank_connections' THEN
    IF coalesce(has_function_privilege(current_user, to_regprocedure('public.erase_user_personal_data(uuid)')::oid, 'EXECUTE'), false)
       AND NEW.status = 'revoked'
       AND NEW.session_id IS NULL
       AND NEW.authorization_id IS NULL
       AND NEW.oauth_state IS NULL
       AND NEW.accounts_data IS NULL
       AND (to_jsonb(NEW) - ARRAY['status','session_id','authorization_id','oauth_state','accounts_data','updated_at'])
         = (to_jsonb(OLD) - ARRAY['status','session_id','authorization_id','oauth_state','accounts_data','updated_at']) THEN
      -- The protected caller already authorized erasure. Keep the same
      -- company coordination, including after membership removal and for an
      -- archived company, but never wait while holding a connection row.
      BEGIN
        PERFORM 1 FROM public.companies WHERE id = NEW.company_id FOR NO KEY UPDATE NOWAIT;
        IF NOT FOUND THEN RAISE EXCEPTION 'CASH_ACCOUNT_COMPANY_NOT_FOUND' USING ERRCODE = 'P0002'; END IF;
      EXCEPTION WHEN lock_not_available THEN
        RAISE EXCEPTION 'CASH_ACCOUNT_OPERATION_BUSY' USING ERRCODE = 'PT409';
      END;
      RETURN NEW;
    END IF;
  END IF;
  IF TG_OP = 'UPDATE' THEN
    IF TG_TABLE_NAME = 'cash_accounts' THEN
      IF to_jsonb(NEW) - ARRAY['balance','available_balance','balance_updated_at','updated_at']
        = to_jsonb(OLD) - ARRAY['balance','available_balance','balance_updated_at','updated_at'] THEN RETURN NEW; END IF;
    ELSIF public.bank_connection_configuration_state(to_jsonb(NEW))
      = public.bank_connection_configuration_state(to_jsonb(OLD)) THEN RETURN NEW;
    END IF;
  END IF;
  FOR v_company IN SELECT DISTINCT id FROM unnest(ARRAY[
    CASE WHEN TG_OP <> 'INSERT' THEN OLD.company_id END,
    CASE WHEN TG_OP <> 'DELETE' THEN NEW.company_id END
  ]) id WHERE id IS NOT NULL ORDER BY id LOOP
    -- Parent deletion already holds this company's row lock. Its FK cascade
    -- runs after the parent row is gone and cannot create a new bank claim.
    IF TG_OP = 'DELETE' AND NOT EXISTS (SELECT 1 FROM public.companies WHERE id = v_company) THEN CONTINUE; END IF;
    PERFORM public.lock_cash_account_company(v_company, false);
  END LOOP;
  IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END;
$$;
