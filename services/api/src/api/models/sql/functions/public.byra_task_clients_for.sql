CREATE FUNCTION public.byra_task_clients_for(p_user_id uuid, p_for_write boolean DEFAULT false) RETURNS TABLE(team_id uuid, company_id uuid)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT tm.team_id, c.id
  FROM public.team_members tm
  JOIN public.teams t
    ON t.id = tm.team_id AND t.kind = 'byra'
  JOIN public.companies c
    ON c.team_id = tm.team_id AND c.archived_at IS NULL
  JOIN public.company_members cm
    ON cm.company_id = c.id AND cm.user_id = tm.user_id
  WHERE tm.user_id = p_user_id
    AND cm.role <> 'invoicer'
    AND (NOT p_for_write OR cm.role <> 'viewer');
$$;
