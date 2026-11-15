CREATE FUNCTION public.user_is_team_admin(p_team_id uuid) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT EXISTS (
    SELECT 1 FROM public.team_members tm
    WHERE tm.team_id = p_team_id
      AND tm.user_id = app.current_user_id()
      AND tm.role IN ('owner', 'admin')
  ) OR EXISTS (
    SELECT 1 FROM public.teams t
    WHERE t.id = p_team_id
      AND t.created_by = app.current_user_id()
  );
$$;
