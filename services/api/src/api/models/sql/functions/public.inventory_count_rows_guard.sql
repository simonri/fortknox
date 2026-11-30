CREATE FUNCTION public.inventory_count_rows_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_count_id uuid;
  v_company uuid;
  v_status text;
  v_signing uuid;
BEGIN
  IF pg_trigger_depth() > 1 OR current_setting('gnubok.allow_delete', true) = 'true' THEN
    IF TG_OP = 'DELETE' THEN
      RETURN OLD;
    END IF;
    RETURN NEW;
  END IF;

  IF TG_OP = 'DELETE' THEN
    v_count_id := OLD.inventory_count_id;
  ELSE
    v_count_id := NEW.inventory_count_id;
  END IF;
  SELECT company_id, status, signing_request_id INTO v_company, v_status, v_signing
    FROM public.inventory_counts WHERE id = v_count_id;
  IF TG_OP <> 'DELETE' THEN
    IF v_company IS DISTINCT FROM NEW.company_id THEN
      RAISE EXCEPTION 'INVENTORY_COUNT_NOT_FOUND: the row belongs to a count of another company' USING ERRCODE = '42501';
    END IF;
  END IF;
  IF v_status IS DISTINCT FROM 'draft' OR v_signing IS NOT NULL THEN
    RAISE EXCEPTION 'INVENTORY_COUNT_LOCKED: the rows of a signed inventory count never change' USING ERRCODE = '55000';
  END IF;
  IF TG_OP = 'UPDATE' AND NEW.inventory_count_id <> OLD.inventory_count_id THEN
    RAISE EXCEPTION 'INVENTORY_COUNT_LOCKED: a row stays on its count' USING ERRCODE = '55000';
  END IF;
  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  RETURN NEW;
END;
$$;
