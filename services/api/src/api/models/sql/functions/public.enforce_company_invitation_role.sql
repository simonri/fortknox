CREATE FUNCTION public.enforce_company_invitation_role() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.role = 'owner' THEN
    RAISE EXCEPTION 'company_invitations: role owner cannot be granted by invitation'
      USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END;
$$;
