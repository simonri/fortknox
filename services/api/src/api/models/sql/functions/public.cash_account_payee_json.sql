CREATE FUNCTION public.cash_account_payee_json(p_cash_account_id uuid) RETURNS jsonb
    LANGUAGE sql STABLE
    SET search_path TO ''
    AS $$
  SELECT jsonb_strip_nulls(jsonb_build_object(
    'bank_name',              NULLIF(btrim(ca.bank_name), ''),
    'clearing_number',        NULLIF(btrim(ca.clearing_number), ''),
    'account_number',         NULLIF(btrim(ca.account_number), ''),
    'bankgiro',               NULLIF(btrim(ca.bankgiro), ''),
    'plusgiro',               NULLIF(btrim(ca.plusgiro), ''),
    'swish',                  NULLIF(btrim(ca.swish), ''),
    'iban',                   NULLIF(upper(regexp_replace(ca.payee_iban, '\s', '', 'g')), ''),
    'bic',                    NULLIF(upper(regexp_replace(ca.bic, '\s', '', 'g')), ''),
    'bank_code',              NULLIF(regexp_replace(ca.bank_code, '\s', '', 'g'), ''),
    'foreign_account_number', NULLIF(regexp_replace(ca.foreign_account_number, '\s', '', 'g'), '')
  ))
  FROM public.cash_accounts ca
  WHERE ca.id = p_cash_account_id;
$$;
