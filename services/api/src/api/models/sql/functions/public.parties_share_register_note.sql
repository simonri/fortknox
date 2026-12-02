CREATE FUNCTION public.parties_share_register_note() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_parts text[] := '{}'::text[];
  v_avstamning boolean;
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM public.share_register_events e
     WHERE e.company_id = NEW.company_id
       AND (e.to_party_id = NEW.id OR e.from_party_id = NEW.id OR e.counterparty_party_id = NEW.id)
  ) THEN
    RETURN NULL;
  END IF;
  -- A company archived by a migration reset takes no writes, and an
  -- avstämningsbolag's register is not kept here.
  IF EXISTS (SELECT 1 FROM public.company_migration_resets m WHERE m.source_company_id = NEW.company_id) THEN
    RETURN NULL;
  END IF;
  SELECT s.is_avstamningsbolag INTO v_avstamning
    FROM public.share_register_settings s WHERE s.company_id = NEW.company_id;
  IF coalesce(v_avstamning, false) THEN
    RETURN NULL;
  END IF;
  IF NEW.display_name IS DISTINCT FROM OLD.display_name THEN
    v_parts := v_parts || format('namnet ändrat från %s till %s', OLD.display_name, NEW.display_name);
  END IF;
  IF NEW.org_number IS DISTINCT FROM OLD.org_number THEN
    v_parts := v_parts || CASE
      WHEN OLD.org_number IS NULL THEN format('organisationsnummer %s infört', NEW.org_number)
      WHEN NEW.org_number IS NULL THEN format('organisationsnummer %s borttaget', OLD.org_number)
      ELSE format('organisationsnumret ändrat från %s till %s', OLD.org_number, NEW.org_number)
    END;
  END IF;
  IF cardinality(v_parts) = 0 THEN
    RETURN NULL;
  END IF;
  INSERT INTO public.share_register_events (company_id, event_date, kind, note, created_by)
  VALUES (
    NEW.company_id,
    public.stockholm_today(),
    'anteckning',
    left(format('%s: %s.', NEW.display_name, array_to_string(v_parts, '; ')), 2000),
    app.current_user_id()
  );
  RETURN NULL;
END;
$$;
