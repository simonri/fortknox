CREATE FUNCTION public.service_account_key_refusal(p_key_hash text) RETURNS text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT 'SERVICE_ACCOUNT_SUSPENDED'::text
  FROM public.api_keys ak
  WHERE ak.revoked_at IS NULL
    AND ak.service_account_id IS NOT NULL
    AND (
      ak.key_hash = p_key_hash
      OR (
        ak.previous_key_hash = p_key_hash
        AND ak.previous_key_expires_at IS NOT NULL
        AND ak.previous_key_expires_at > now()
      )
    )
    AND NOT public.service_account_is_active(ak.service_account_id)
  LIMIT 1;
$$;
