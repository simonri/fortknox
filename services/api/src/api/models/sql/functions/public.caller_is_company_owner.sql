CREATE FUNCTION public.caller_is_company_owner(p_company_id uuid) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT p_company_id IS NOT NULL AND EXISTS (
    SELECT 1 FROM public.company_members cm
    WHERE cm.user_id = app.current_user_id() AND cm.company_id = p_company_id AND cm.role = 'owner'
  );
$$;
