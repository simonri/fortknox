CREATE FUNCTION public.lock_bank_provider_session(p_provider text, p_session_id text) RETURNS void
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF nullif(p_provider,'') IS NULL OR nullif(p_session_id,'') IS NULL THEN
    RAISE EXCEPTION 'BANK_SESSION_ID_REQUIRED' USING ERRCODE = '22023';
  END IF;
  IF NOT pg_try_advisory_xact_lock(hashtextextended('bank-session:' || jsonb_build_array(p_provider,p_session_id)::text,0)) THEN
    RAISE EXCEPTION 'BANK_SESSION_BUSY' USING ERRCODE = 'PT409';
  END IF;
END;
$$;
