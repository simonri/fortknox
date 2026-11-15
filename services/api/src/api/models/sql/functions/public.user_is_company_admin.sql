CREATE FUNCTION public.user_is_company_admin(p_company_id uuid) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT EXISTS (
    SELECT 1 FROM public.company_members cm
    WHERE cm.company_id = p_company_id
      AND cm.user_id = app.current_user_id()
      AND cm.role IN ('owner', 'admin')
  );
$$;
