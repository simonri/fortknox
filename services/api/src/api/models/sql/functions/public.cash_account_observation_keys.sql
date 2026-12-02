CREATE FUNCTION public.cash_account_observation_keys() RETURNS text[]
    LANGUAGE sql IMMUTABLE
    SET search_path TO ''
    AS $$
  SELECT ARRAY['balance', 'available_balance', 'balance_updated_at', 'balance_reference', 'updated_at']
$$;
