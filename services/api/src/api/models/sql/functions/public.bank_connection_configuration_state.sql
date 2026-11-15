CREATE FUNCTION public.bank_connection_configuration_state(p_row jsonb) RETURNS jsonb
    LANGUAGE sql IMMUTABLE
    SET search_path TO ''
    AS $$
  SELECT jsonb_build_object('id', p_row->'id', 'company', p_row->'company_id',
    'session', p_row->'session_id', 'status', p_row->'status',
    'superseded_by', p_row->'superseded_by', 'oauth_state', p_row->'oauth_state',
    'consent_expires', p_row->'consent_expires', 'provider', p_row->'provider',
    'bank_name', p_row->'bank_name', 'psu_type', p_row->'psu_type',
    'accounts', (SELECT coalesce(jsonb_agg(a - ARRAY['balance','available_balance',
      'balance_updated_at','accepted_history_days','dedup_scope'] ORDER BY a->>'uid'), '[]')
      FROM jsonb_array_elements(coalesce(nullif(p_row->'accounts_data', 'null'::jsonb), '[]')) a));
$$;
