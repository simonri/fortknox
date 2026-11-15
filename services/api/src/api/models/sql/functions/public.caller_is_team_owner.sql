CREATE FUNCTION public.caller_is_team_owner(p_team_id uuid) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT p_team_id IS NOT NULL AND EXISTS (
    SELECT 1 FROM public.team_members tm
    WHERE tm.user_id = app.current_user_id() AND tm.team_id = p_team_id AND tm.role = 'owner'
  );
$$;
