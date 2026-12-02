CREATE FUNCTION public.block_cancel_invoice_with_open_collection_case() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF EXISTS (SELECT 1 FROM public.collection_cases c WHERE c.invoice_id = NEW.id AND c.is_open) THEN
    RAISE EXCEPTION 'COLLECTION_CASE_OPEN: withdraw the open collection case before cancelling the invoice'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
