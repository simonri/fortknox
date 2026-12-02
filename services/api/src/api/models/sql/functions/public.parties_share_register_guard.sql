CREATE FUNCTION public.parties_share_register_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  -- The service role (an import, a job, an approved proposal) is not a
  -- signed-in member; a signed-in caller must be the owner or an admin, also
  -- when another row's trigger makes the change for them.
  IF app.current_user_id() IS NULL OR public.user_is_company_admin(NEW.company_id) THEN
    RETURN NEW;
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM public.share_register_events e
     WHERE e.company_id = NEW.company_id
       AND (e.to_party_id = NEW.id OR e.from_party_id = NEW.id OR e.counterparty_party_id = NEW.id)
  ) THEN
    RETURN NEW;
  END IF;
  RAISE EXCEPTION 'SHARE_REGISTER_HOLDER_ADMIN_ONLY: only the owner or an admin changes the name or the organisationsnummer of a party the aktiebok names'
    USING ERRCODE = 'insufficient_privilege';
END;
$$;
