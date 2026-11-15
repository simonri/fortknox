CREATE FUNCTION public.clear_supplier_invoice_bank_entered() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF OLD.bank_entered_at IS NOT NULL
     AND NEW.bank_entered_at IS NOT DISTINCT FROM OLD.bank_entered_at
     AND (
       NEW.paid_amount > OLD.paid_amount + 0.005
       OR (NEW.status = 'paid' AND OLD.status IS DISTINCT FROM 'paid')
     ) THEN
    NEW.bank_entered_at := NULL;
  END IF;
  RETURN NEW;
END;
$$;
