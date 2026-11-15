CREATE FUNCTION public.enforce_company_member_role_on_insert() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
  caller_role text;
BEGIN
  -- Service role and direct SQL (migration apply, admin console) have no
  -- auth context; pass through unchanged.
  IF app.current_user_id() IS NULL THEN
    RETURN NEW;
  END IF;

  -- Only the 'owner' role is gated; admin/member/viewer pass through so that
  -- admins retain the ability to add non-owner members.
  IF NEW.role IS DISTINCT FROM 'owner' THEN
    RETURN NEW;
  END IF;

  caller_role := public.user_role_in_company(NEW.company_id);

  -- Existing owners can always mint owners.
  IF caller_role = 'owner' THEN
    RETURN NEW;
  END IF;

  -- Bootstrap: create_company_with_owner RPC inserts the first owner
  -- membership. The caller has no prior membership (caller_role IS NULL)
  -- and inserts themselves. Reject if an owner already exists to prevent
  -- this path from being reused to mint a second owner.
  IF caller_role IS NULL
     AND NEW.user_id = app.current_user_id()
     AND NOT EXISTS (
       SELECT 1 FROM public.company_members
       WHERE company_id = NEW.company_id
         AND role = 'owner'
     )
  THEN
    RETURN NEW;
  END IF;

  RAISE EXCEPTION
    'Only owners can add members with role ''owner'' (your role: %)',
    COALESCE(caller_role, 'none');
END;
$$;
