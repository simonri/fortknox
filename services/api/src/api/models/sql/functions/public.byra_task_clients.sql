CREATE FUNCTION public.byra_task_clients(p_for_write boolean DEFAULT false) RETURNS TABLE(team_id uuid, company_id uuid)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT r.team_id, r.company_id
  FROM public.byra_task_clients_for((SELECT app.current_user_id()), p_for_write) r;
$$;
