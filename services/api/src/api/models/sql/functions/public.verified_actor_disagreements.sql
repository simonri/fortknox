CREATE FUNCTION public.verified_actor_disagreements(p_company_id uuid DEFAULT NULL::uuid, p_since timestamp with time zone DEFAULT NULL::timestamp with time zone) RETURNS TABLE(journal_entry_id uuid, company_id uuid, voucher_series text, voucher_number integer, committed_at timestamp with time zone, asserted_actor_type text, asserted_actor_label text, asserted_user_id uuid, verified_role text, verified_uid uuid, reason text)
    LANGUAGE sql STABLE
    SET search_path TO 'public'
    AS $$
  SELECT je.id,
         je.company_id,
         je.voucher_series,
         je.voucher_number,
         je.committed_at,
         je.committed_actor_type,
         je.committed_actor_label,
         je.user_id,
         je.committed_auth_role,
         je.committed_auth_uid,
         r.reason
    FROM public.journal_entries je
    CROSS JOIN LATERAL (
      SELECT 'end_user_asserted_machine_actor'::text AS reason
       WHERE je.committed_auth_role = 'authenticated'
         AND je.committed_actor_type IN ('cron', 'system')
      UNION ALL
      SELECT 'end_user_asserted_key_actor'
       WHERE je.committed_auth_role = 'authenticated'
         AND je.committed_actor_type IN ('service_account', 'api_key', 'mcp_oauth')
      UNION ALL
      SELECT 'verified_uid_differs_from_entry_user'
       WHERE je.committed_auth_uid IS NOT NULL
         AND je.committed_auth_uid IS DISTINCT FROM je.user_id
      UNION ALL
      SELECT 'end_user_without_uid'
       WHERE je.committed_auth_role = 'authenticated'
         AND je.committed_auth_uid IS NULL
    ) r
   WHERE je.committed_auth_role IS NOT NULL
     AND (p_company_id IS NULL OR je.company_id = p_company_id)
     AND (p_since IS NULL OR je.committed_at >= p_since)
   ORDER BY je.committed_at, je.id, r.reason;
$$;
