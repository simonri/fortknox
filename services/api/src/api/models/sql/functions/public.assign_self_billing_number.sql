CREATE FUNCTION public.assign_self_billing_number() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_prefix text;
  v_next integer;
  v_floor integer;
  v_number integer;
BEGIN
  IF NEW.self_billing_number IS NOT NULL OR NEW.supplier_invoice_number IS NOT NULL THEN
    RAISE EXCEPTION 'SI_SELF_BILL_NUMBER_ASSIGNED: a self-billing invoice takes its number from the series; do not supply one'
      USING ERRCODE = 'P0001';
  END IF;

  -- The settings row is the series lock: two concurrent inserts queue here.
  SELECT cs.self_billing_prefix, cs.next_self_billing_number
    INTO v_prefix, v_next
    FROM public.company_settings cs
   WHERE cs.company_id = NEW.company_id
   FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'SI_SELF_BILL_NUMBER_ASSIGNED: company settings not found for company %', NEW.company_id
      USING ERRCODE = 'P0001';
  END IF;

  SELECT COALESCE(MAX(si.self_billing_number), 0) + 1
    INTO v_floor
    FROM public.supplier_invoices si
   WHERE si.company_id = NEW.company_id
     AND si.self_billing_number IS NOT NULL;

  v_number := GREATEST(v_next, v_floor);

  UPDATE public.company_settings
     SET next_self_billing_number = v_number + 1,
         updated_at = now()
   WHERE company_id = NEW.company_id;

  NEW.self_billing_number := v_number;
  NEW.supplier_invoice_number :=
    v_prefix || LPAD(v_number::text, GREATEST(3, length(v_number::text)), '0');
  RETURN NEW;
END;
$$;
