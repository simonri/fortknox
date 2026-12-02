CREATE FUNCTION public.event_data_without_personal_details(p_value jsonb, p_key text DEFAULT NULL::text) RETURNS jsonb
    LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE
    SET search_path TO ''
    AS $_$
DECLARE
  v_text text;
  v_out jsonb;
BEGIN
  CASE jsonb_typeof(p_value)
    WHEN 'object' THEN
      SELECT coalesce(jsonb_object_agg(e.key, public.event_data_without_personal_details(e.value, e.key)), '{}'::jsonb)
        INTO v_out
        FROM jsonb_each(p_value) AS e
       WHERE e.key ~ '^[A-Za-z0-9_.:-]{1,64}$';
      RETURN v_out;
    WHEN 'array' THEN
      -- An element is judged under the key of its array.
      SELECT coalesce(jsonb_agg(public.event_data_without_personal_details(e.value, p_key) ORDER BY e.n), '[]'::jsonb)
        INTO v_out
        FROM jsonb_array_elements(p_value) WITH ORDINALITY AS e(value, n);
      RETURN v_out;
    WHEN 'string' THEN
      v_text := p_value #>> '{}';
      IF v_text ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
         OR (v_text ~ '^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}(:?\d{2})?)?)?$'
             AND coalesce(p_key, '') !~* 'birth')
         OR (p_key = ANY ('{status,previous_status,previousStatus,new_status,newStatus,admission_state,
                            type,kind,document_type,documentKind,kind_hint,line_type,entity_type,customer_type,
                            supplier_type,deduction_type,payment_reference_type,committed_actor_type,
                            committed_auth_role,role,source,source_type,import_source,intake_source,upload_source,
                            created_via,createdVia,provider,trigger,method,commit_method,transaction_method,
                            reconciliation_method,potential_match_method,link_basis,channel,currency,
                            default_currency,vat_treatment,vatTreatment,moms_ruta,taxCode,tax_code,vat_code,
                            voucher_series,source_voucher_series,unit,category,language,country,legibility,
                            errorClass,error_code,errorCode}'::text[])
             AND v_text ~ '^[A-Za-z0-9_.:-]{1,64}$')
         OR (p_key = ANY ('{account,account_number,accountNumber,default_expense_account,
                            default_revenue_account,revenue_account,expense_account,settlement_account,
                            debit_account,credit_account,vat_account}'::text[])
             AND v_text ~ '^[0-9]{4}$')
      THEN
        RETURN p_value;
      END IF;
      RETURN 'null'::jsonb;
    ELSE
      RETURN p_value;
  END CASE;
END;
$_$;
