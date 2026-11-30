CREATE FUNCTION public.invoices_sync_autogiro_payer_number() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'UPDATE' AND OLD.status IS DISTINCT FROM 'draft' THEN
    NEW.autogiro_payer_number := OLD.autogiro_payer_number;
    RETURN NEW;
  END IF;
  IF NEW.status IS DISTINCT FROM 'draft' THEN
    -- Issued now (the draft's value stands) or inserted already issued (an
    -- import: it never told the customer about Autogiro).
    IF TG_OP = 'INSERT' THEN
      NEW.autogiro_payer_number := NULL;
    END IF;
    RETURN NEW;
  END IF;
  IF NEW.document_type IS DISTINCT FROM 'invoice'
     OR NEW.credited_invoice_id IS NOT NULL
     OR NEW.currency IS DISTINCT FROM 'SEK'
     OR NEW.customer_id IS NULL THEN
    NEW.autogiro_payer_number := NULL;
    RETURN NEW;
  END IF;
  NEW.autogiro_payer_number := (
    SELECT m.payer_number
    FROM public.autogiro_mandates m
    WHERE m.company_id = NEW.company_id
      AND m.customer_id = NEW.customer_id
      AND m.status = 'active'
    LIMIT 1
  );
  RETURN NEW;
END;
$$;
