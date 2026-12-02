CREATE FUNCTION public.service_account_is_active(p_service_account_id uuid) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT EXISTS (
    SELECT 1
    FROM public.service_accounts sa
    JOIN public.companies c
      ON c.id = sa.company_id AND c.archived_at IS NULL
    JOIN public.company_members cm
      ON cm.company_id = sa.company_id AND cm.user_id = sa.sponsor_user_id
    WHERE sa.id = p_service_account_id
      AND sa.revoked_at IS NULL
      AND cm.role IN ('owner', 'admin')
  );
$$;
