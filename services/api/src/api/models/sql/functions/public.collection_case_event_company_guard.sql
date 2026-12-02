CREATE FUNCTION public.collection_case_event_company_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM public.collection_cases c WHERE c.id = NEW.case_id AND c.company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'A collection case event belongs to its case''s company'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
