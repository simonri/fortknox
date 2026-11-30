CREATE FUNCTION public.ledger_account_days_lock_key(p_company_id uuid) RETURNS bigint
    LANGUAGE sql IMMUTABLE
    SET search_path TO ''
    AS $$
  SELECT hashtextextended('ledger_account_days:' || p_company_id::text, 0)
$$;
