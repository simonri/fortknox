CREATE FUNCTION public.mirror_invoice_payee_defaults(p_company_id uuid, p_drop_currency text DEFAULT NULL::text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_map jsonb;
  v_sek jsonb;
  v_write_legacy boolean;
BEGIN
  SELECT COALESCE(cs.invoice_payment_accounts, '{}'::jsonb)
    INTO v_map
    FROM public.company_settings cs
   WHERE cs.company_id = p_company_id;
  IF NOT FOUND THEN
    RETURN;
  END IF;

  IF p_drop_currency IS NOT NULL THEN
    v_map := v_map - p_drop_currency;
  END IF;

  SELECT COALESCE(v_map || jsonb_object_agg(d.currency, public.cash_account_payee_json(d.cash_account_id)), v_map)
    INTO v_map
    FROM public.invoice_payee_defaults d
   WHERE d.company_id = p_company_id;

  v_write_legacy := (v_map ? 'SEK') OR p_drop_currency = 'SEK';
  v_sek := v_map -> 'SEK';

  UPDATE public.company_settings cs
     SET invoice_payment_accounts = v_map,
         bank_name       = CASE WHEN v_write_legacy THEN v_sek ->> 'bank_name'       ELSE cs.bank_name END,
         clearing_number = CASE WHEN v_write_legacy THEN v_sek ->> 'clearing_number' ELSE cs.clearing_number END,
         account_number  = CASE WHEN v_write_legacy THEN v_sek ->> 'account_number'  ELSE cs.account_number END,
         bankgiro        = CASE WHEN v_write_legacy THEN v_sek ->> 'bankgiro'        ELSE cs.bankgiro END,
         plusgiro        = CASE WHEN v_write_legacy THEN v_sek ->> 'plusgiro'        ELSE cs.plusgiro END,
         swish           = CASE WHEN v_write_legacy THEN v_sek ->> 'swish'           ELSE cs.swish END,
         iban            = CASE WHEN v_write_legacy THEN v_sek ->> 'iban'            ELSE cs.iban END,
         bic             = CASE WHEN v_write_legacy THEN v_sek ->> 'bic'             ELSE cs.bic END
   WHERE cs.company_id = p_company_id
     AND (
       cs.invoice_payment_accounts IS DISTINCT FROM v_map
       OR (v_write_legacy AND (
         cs.bank_name       IS DISTINCT FROM (v_sek ->> 'bank_name')
         OR cs.clearing_number IS DISTINCT FROM (v_sek ->> 'clearing_number')
         OR cs.account_number  IS DISTINCT FROM (v_sek ->> 'account_number')
         OR cs.bankgiro        IS DISTINCT FROM (v_sek ->> 'bankgiro')
         OR cs.plusgiro        IS DISTINCT FROM (v_sek ->> 'plusgiro')
         OR cs.swish           IS DISTINCT FROM (v_sek ->> 'swish')
         OR cs.iban            IS DISTINCT FROM (v_sek ->> 'iban')
         OR cs.bic             IS DISTINCT FROM (v_sek ->> 'bic')
       ))
     );
END;
$$;
