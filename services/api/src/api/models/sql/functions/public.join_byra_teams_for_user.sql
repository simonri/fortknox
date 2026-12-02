CREATE FUNCTION public.join_byra_teams_for_user(p_user_id uuid) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_email text;
BEGIN
  SELECT lower(u.email) INTO v_email
  FROM public.users u
  WHERE u.id = p_user_id
    AND u.email_verified;

  IF v_email IS NULL THEN
    RETURN;
  END IF;

  INSERT INTO public.team_members (team_id, user_id, role)
  SELECT DISTINCT ON (b.team_id) b.team_id, p_user_id, a.team_role
  FROM public.brand_signup_allowlist a
  JOIN public.brands b ON b.id = a.brand_id
  WHERE a.email = v_email
    AND a.team_role IS NOT NULL
  ORDER BY b.team_id,
    CASE a.team_role WHEN 'owner' THEN 1 WHEN 'admin' THEN 2 ELSE 3 END
  ON CONFLICT (team_id, user_id) DO NOTHING;
END;
$$;
