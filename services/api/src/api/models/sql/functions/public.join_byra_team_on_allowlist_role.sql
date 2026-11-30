CREATE FUNCTION public.join_byra_team_on_allowlist_role() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_user_id uuid;
BEGIN
  FOR v_user_id IN
    SELECT u.id
    FROM public.users u
    WHERE lower(u.email) = NEW.email
      AND u.email_verified
  LOOP
    PERFORM public.join_byra_teams_for_user(v_user_id);
  END LOOP;
  RETURN NULL;
END;
$$;
