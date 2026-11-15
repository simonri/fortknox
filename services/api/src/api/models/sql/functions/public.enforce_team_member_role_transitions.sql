CREATE FUNCTION public.enforce_team_member_role_transitions() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF app.current_user_id() IS NULL OR pg_trigger_depth() > 1 THEN
    RETURN NEW;
  END IF;

  IF TG_OP = 'INSERT' THEN
    IF NEW.role = 'owner'
       AND NOT public.caller_is_team_owner(NEW.team_id)
       AND NOT (
         NEW.user_id = app.current_user_id()
         AND NOT EXISTS (
           SELECT 1 FROM public.team_members tm
           WHERE tm.team_id = NEW.team_id AND tm.role = 'owner'
         )
       ) THEN
      RAISE EXCEPTION 'team_members: only a team owner can add another owner'
        USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
  END IF;

  IF NEW.user_id IS DISTINCT FROM OLD.user_id
     OR NEW.team_id IS DISTINCT FROM OLD.team_id THEN
    RAISE EXCEPTION 'team_members: user_id and team_id are immutable'
      USING ERRCODE = '42501';
  END IF;

  -- Team admins keep the pre-existing ability to move members between the
  -- non-owner roles; anything touching 'owner' needs a team owner.
  IF NEW.role IS DISTINCT FROM OLD.role
     AND NOT public.caller_is_team_owner(OLD.team_id)
     AND NOT (
       public.user_is_team_admin(OLD.team_id)
       AND OLD.role <> 'owner' AND NEW.role <> 'owner'
     ) THEN
    RAISE EXCEPTION 'team_members: only a team owner can grant or remove the owner role'
      USING ERRCODE = '42501';
  END IF;

  RETURN NEW;
END;
$$;
