CREATE FUNCTION public.invoices_quote_defaults() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF NEW.document_type = 'quote' THEN
    IF NEW.quote_status IS NULL THEN
      NEW.quote_status := 'open';
    END IF;
    IF NEW.valid_until IS NULL THEN
      NEW.valid_until := NEW.due_date;
    END IF;
    -- Keep the mirror honest whichever side a writer touched.
    IF TG_OP = 'UPDATE' AND NEW.valid_until IS DISTINCT FROM OLD.valid_until THEN
      NEW.due_date := NEW.valid_until;
    ELSIF TG_OP = 'UPDATE' AND NEW.due_date IS DISTINCT FROM OLD.due_date THEN
      NEW.valid_until := NEW.due_date;
    ELSE
      NEW.due_date := NEW.valid_until;
    END IF;
  END IF;
  RETURN NEW;
END;
$$;
