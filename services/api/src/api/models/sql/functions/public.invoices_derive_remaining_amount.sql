CREATE FUNCTION public.invoices_derive_remaining_amount() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF COALESCE(NEW.remaining_amount, 0) = 0
     AND NEW.credited_invoice_id IS NULL
     AND COALESCE(NEW.document_type, 'invoice') = 'invoice'
     AND COALESCE(NEW.total, 0) > 0
     AND COALESCE(NEW.status, 'draft') NOT IN ('paid', 'cancelled', 'credited')
  THEN
    NEW.remaining_amount := GREATEST(
      0,
      ROUND((
        NEW.total
        - COALESCE(NEW.paid_amount, 0)
        - COALESCE(NEW.deduction_total, 0)
        + COALESCE(NEW.deduction_reclaimed_total, 0)
      )::numeric, 2)
    );
  END IF;
  RETURN NEW;
END;
$$;
