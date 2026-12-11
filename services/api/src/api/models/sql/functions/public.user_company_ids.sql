CREATE FUNCTION public.user_company_ids() RETURNS SETOF uuid
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT cm.company_id
  FROM public.company_members cm
  JOIN public.companies c ON c.id = cm.company_id
  WHERE cm.user_id = app.current_user_id()
    AND cm.role <> 'invoicer'
    AND c.archived_at IS NULL;
$$;
