CREATE FUNCTION public.enforce_ef_no_owner_employee() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
  v_entity_type text;
BEGIN
  -- Only owner/board employment types are constrained; ordinary employees are
  -- allowed for every entity type, so leave those untouched.
  IF NEW.employment_type NOT IN ('company_owner', 'board_member') THEN
    RETURN NEW;
  END IF;

  -- Resolve the company's effective entity type: company_settings is the
  -- read-primary source the app uses, with companies as the canonical
  -- fallback (mirrors lib/company/context.getCompanyEntityType()).
  v_entity_type := COALESCE(
    (SELECT cs.entity_type FROM public.company_settings cs WHERE cs.company_id = NEW.company_id),
    (SELECT c.entity_type FROM public.companies c WHERE c.id = NEW.company_id)
  );

  IF v_entity_type = 'enskild_firma' THEN
    RAISE EXCEPTION 'En enskild firma kan inte ha sin ägare eller styrelse som anställd (employment_type=%). Ägaren tar ut pengar via eget uttag (konto 2013), inte lön.', NEW.employment_type
      USING ERRCODE = 'check_violation';
  END IF;

  RETURN NEW;
END;
$$;
