CREATE FUNCTION public.collection_sweep_hit_shape_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    IF NEW.company_id <> OLD.company_id OR NEW.case_id <> OLD.case_id OR NEW.transaction_id <> OLD.transaction_id THEN
      RAISE EXCEPTION 'A collection sweep hit keeps its company, case and bank row'
        USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM public.collection_cases c WHERE c.id = NEW.case_id AND c.company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'A collection sweep hit belongs to its case''s company'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
