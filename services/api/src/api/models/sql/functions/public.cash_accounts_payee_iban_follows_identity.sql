CREATE FUNCTION public.cash_accounts_payee_iban_follows_identity() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
DECLARE
  v_old_identity text := public.normalize_iban(OLD.iban);
  v_new_identity text := public.normalize_iban(NEW.iban);
BEGIN
  IF v_old_identity IS NULL
    OR v_new_identity IS NULL
    OR v_new_identity = v_old_identity
    OR NEW.payee_iban IS DISTINCT FROM OLD.payee_iban
    OR public.normalize_iban(OLD.payee_iban) IS DISTINCT FROM v_old_identity
  THEN
    RETURN NEW;
  END IF;
  -- The same writers cash_accounts_payee_admin_only lets change a payee
  -- column; a member's identity write leaves the printed IBAN alone.
  IF app.current_user_id() IS NOT NULL AND NOT public.user_is_company_admin(NEW.company_id) THEN
    RETURN NEW;
  END IF;
  NEW.payee_iban := v_new_identity;
  RETURN NEW;
END;
$$;
