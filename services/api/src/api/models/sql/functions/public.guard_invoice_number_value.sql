CREATE FUNCTION public.guard_invoice_number_value() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_key text;
  v_taken text;
BEGIN
  IF NEW.invoice_number IS NULL THEN
    RETURN NEW;
  END IF;
  IF TG_OP = 'UPDATE' AND NEW.invoice_number IS NOT DISTINCT FROM OLD.invoice_number THEN
    RETURN NEW;
  END IF;

  v_key := public.invoice_number_value_key(NEW.invoice_number);

  -- Writers of one value in one company take turns here, so the second of
  -- two concurrent writes of '1' and '001' sees the first one's row.
  PERFORM pg_catalog.pg_advisory_xact_lock(
    pg_catalog.hashtextextended('invoice_number_value:' || NEW.company_id::text || ':' || v_key, 0)
  );

  -- An exact repeat of the text is left to idx_invoices_company_invoice_number,
  -- which callers already answer as a unique violation.
  SELECT i.invoice_number INTO v_taken
  FROM public.invoices i
  WHERE i.company_id = NEW.company_id
    AND i.invoice_number IS NOT NULL
    AND public.invoice_number_value_key(i.invoice_number) = v_key
    AND i.invoice_number <> NEW.invoice_number
    AND i.id <> NEW.id
  LIMIT 1;

  IF FOUND THEN
    RAISE EXCEPTION 'INVOICE_NUMBER_TAKEN'
      USING ERRCODE = 'unique_violation',
            DETAIL = pg_catalog.json_build_object(
              'invoice_number', NEW.invoice_number,
              'existing_invoice_number', v_taken
            )::text;
  END IF;

  RETURN NEW;
END;
$$;
