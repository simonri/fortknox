CREATE FUNCTION public.caller_can_write_company(p_company_id uuid) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  -- No archived_at filter here: archived companies are already frozen by the
  -- migration-reset triggers, which must keep producing their own message.
  SELECT p_company_id IS NOT NULL AND EXISTS (
    SELECT 1
    FROM public.company_members cm
    WHERE cm.user_id = app.current_user_id()
      AND cm.company_id = p_company_id
      AND cm.role NOT IN ('viewer', 'invoicer')
  );
$$;
