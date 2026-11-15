CREATE FUNCTION public.user_role_in_company(p_company_id uuid) RETURNS text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT role FROM public.company_members
  WHERE company_id = p_company_id AND user_id = app.current_user_id();
$$;
