CREATE FUNCTION public.enforce_company_member_role_transitions() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  caller_role text;
BEGIN
  -- Service role, SECURITY DEFINER cascades, and direct SQL have no auth context.
  IF app.current_user_id() IS NULL THEN
    RETURN NEW;
  END IF;

  -- Trigger-cascaded writes come from our own sync triggers
  -- (team_member_sync_role_update), not from a direct user statement.
  IF pg_trigger_depth() > 1 THEN
    RETURN NEW;
  END IF;

  -- Who a membership row belongs to is never editable: re-pointing the owner
  -- row's user_id was an admin -> owner takeover.
  IF NEW.user_id IS DISTINCT FROM OLD.user_id
     OR NEW.company_id IS DISTINCT FROM OLD.company_id THEN
    RAISE EXCEPTION 'company_members: user_id and company_id are immutable'
      USING ERRCODE = '42501';
  END IF;

  -- Nothing to enforce if the role field isn't changing.
  IF NEW.role IS NOT DISTINCT FROM OLD.role THEN
    RETURN NEW;
  END IF;

  caller_role := public.user_role_in_company(OLD.company_id);

  IF caller_role IS DISTINCT FROM 'owner' THEN
    RAISE EXCEPTION
      'Only owners can change member roles (your role: %)',
      COALESCE(caller_role, 'none');
  END IF;

  RETURN NEW;
END;
$$;
