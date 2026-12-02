CREATE FUNCTION public.api_key_is_connector(p_name text, p_refresh_token_hash text, p_service_account_id uuid) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'public'
    AS $$
  SELECT p_service_account_id IS NULL
     AND (p_name IS NOT DISTINCT FROM 'MCP-klient (OAuth)' OR p_refresh_token_hash IS NOT NULL);
$$;
