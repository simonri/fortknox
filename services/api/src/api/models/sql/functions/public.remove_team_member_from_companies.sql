CREATE FUNCTION public.remove_team_member_from_companies() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  DELETE FROM public.company_members
  WHERE user_id = OLD.user_id
    AND source = 'team'
    AND company_id IN (
      SELECT c.id
      FROM public.companies c
      WHERE c.team_id = OLD.team_id
    );

  RETURN OLD;
END;
$$;
