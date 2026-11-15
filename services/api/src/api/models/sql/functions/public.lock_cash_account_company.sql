CREATE FUNCTION public.lock_cash_account_company(p_company_id uuid) RETURNS void
    LANGUAGE sql
    SET search_path TO ''
    AS $$ SELECT public.lock_cash_account_company(p_company_id, true) $$;

CREATE FUNCTION public.lock_cash_account_company(p_company_id uuid, p_wait boolean) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
  IF (public.jwt_caller_is_end_user()
      OR current_setting('role', true) IN ('authenticated', 'anon')
      OR app.current_user_id() IS NOT NULL)
     AND NOT public.caller_can_write_company(p_company_id) THEN
    RAISE EXCEPTION 'CASH_ACCOUNT_COMPANY_WRITE_DENIED' USING ERRCODE = '42501';
  END IF;
  IF p_wait THEN
    PERFORM 1 FROM public.companies WHERE id = p_company_id FOR NO KEY UPDATE;
  ELSE
    PERFORM 1 FROM public.companies WHERE id = p_company_id FOR NO KEY UPDATE NOWAIT;
  END IF;
  IF NOT FOUND THEN RAISE EXCEPTION 'CASH_ACCOUNT_COMPANY_NOT_FOUND' USING ERRCODE = 'P0002'; END IF;
EXCEPTION WHEN lock_not_available THEN
  RAISE EXCEPTION 'CASH_ACCOUNT_OPERATION_BUSY' USING ERRCODE = 'PT409';
END;
$$;
