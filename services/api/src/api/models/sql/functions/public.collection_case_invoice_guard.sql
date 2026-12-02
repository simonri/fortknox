CREATE FUNCTION public.collection_case_invoice_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_invoice record;
  v_connection record;
BEGIN
  IF TG_OP = 'UPDATE' THEN
    IF NEW.company_id <> OLD.company_id OR NEW.invoice_id <> OLD.invoice_id OR NEW.connection_id <> OLD.connection_id THEN
      RAISE EXCEPTION 'A collection case keeps its company, invoice and connection'
        USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;

  SELECT i.company_id, i.status, i.document_type, i.credited_invoice_id, i.is_self_billed,
         i.remaining_amount, i.deduction_reclaimed_total
    INTO v_invoice
    FROM public.invoices i
   WHERE i.id = NEW.invoice_id;
  IF NOT FOUND OR v_invoice.company_id <> NEW.company_id THEN
    RAISE EXCEPTION 'COLLECTION_CASE_INVOICE_INVALID: the invoice does not belong to the company'
      USING ERRCODE = 'check_violation';
  END IF;
  IF v_invoice.document_type IS DISTINCT FROM 'invoice'
     OR v_invoice.credited_invoice_id IS NOT NULL
     OR COALESCE(v_invoice.is_self_billed, false) THEN
    RAISE EXCEPTION 'COLLECTION_CASE_INVOICE_INVALID: only the company''s own customer invoices can be handed over'
      USING ERRCODE = 'check_violation';
  END IF;
  IF v_invoice.status NOT IN ('sent', 'overdue', 'partially_paid') OR COALESCE(v_invoice.remaining_amount, 0) <= 0 THEN
    RAISE EXCEPTION 'COLLECTION_CASE_INVOICE_INVALID: the invoice is not issued and owed (status %)', v_invoice.status
      USING ERRCODE = 'check_violation';
  END IF;
  IF COALESCE(v_invoice.deduction_reclaimed_total, 0) <> 0 THEN
    RAISE EXCEPTION 'COLLECTION_CASE_INVOICE_INVALID: a ROT/RUT share refused by Skatteverket is not handed over'
      USING ERRCODE = 'check_violation';
  END IF;

  SELECT cc.company_id, cc.state INTO v_connection
    FROM public.collection_connections cc
   WHERE cc.id = NEW.connection_id;
  IF NOT FOUND OR v_connection.company_id <> NEW.company_id OR v_connection.state <> 'active' THEN
    RAISE EXCEPTION 'COLLECTION_CASE_CONNECTION_INVALID: the company''s connection is not active'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
