CREATE FUNCTION public.sync_team_member_to_companies() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_company_role text;
BEGIN
  -- A member limited to chosen companies gets them from
  -- set_team_member_companies(), never from the team as a whole.
  IF NOT NEW.all_companies THEN
    RETURN NEW;
  END IF;

  v_company_role := CASE
    WHEN NEW.role IN ('owner', 'admin') THEN 'admin'
    ELSE 'member'
  END;

  INSERT INTO public.company_members (company_id, user_id, role, source)
  SELECT company.id, NEW.user_id, v_company_role, 'team'
  FROM public.companies company
  WHERE company.team_id = NEW.team_id
    AND company.archived_at IS NULL
  ON CONFLICT (company_id, user_id) DO NOTHING;

  RETURN NEW;
END;
$$;
