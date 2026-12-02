CREATE FUNCTION public.bank_session_namespace(p_aggregator text) RETURNS text
    LANGUAGE sql IMMUTABLE
    SET search_path TO ''
    AS $$
  SELECT CASE p_aggregator WHEN 'open_payments' THEN 'openpayments' ELSE 'enablebanking' END;
$$;
