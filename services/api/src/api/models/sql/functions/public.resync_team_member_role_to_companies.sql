CREATE FUNCTION public.resync_team_member_role_to_companies() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_company_role text;
BEGIN
  -- Same mapping as sync_team_member_to_companies: team owner/admin becomes
  -- company admin, else member. Company 'owner' stays reserved for whoever
  -- created that specific company, so this can never mint a company owner.
  v_company_role := CASE
    WHEN NEW.role IN ('owner', 'admin') THEN 'admin'
    ELSE 'member'
  END;

  UPDATE public.company_members cm
  SET role = v_company_role
  WHERE cm.user_id = NEW.user_id
    AND cm.source = 'team'
    AND cm.role IS DISTINCT FROM v_company_role
    AND cm.company_id IN (
      SELECT c.id
      FROM public.companies c
      WHERE c.team_id = NEW.team_id
    );

  RETURN NEW;
END;
$$;
