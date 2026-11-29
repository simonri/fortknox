CREATE FUNCTION public.cash_forecast_rows_same_company() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF NEW.invoice_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM public.invoices i WHERE i.id = NEW.invoice_id AND i.company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'cash_forecast_rows: invoice % belongs to another company', NEW.invoice_id
      USING ERRCODE = '23503';
  END IF;
  IF NEW.supplier_invoice_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM public.supplier_invoices s WHERE s.id = NEW.supplier_invoice_id AND s.company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'cash_forecast_rows: supplier invoice % belongs to another company', NEW.supplier_invoice_id
      USING ERRCODE = '23503';
  END IF;
  IF NEW.matched_transaction_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM public.transactions t WHERE t.id = NEW.matched_transaction_id AND t.company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'cash_forecast_rows: transaction % belongs to another company', NEW.matched_transaction_id
      USING ERRCODE = '23503';
  END IF;
  IF NEW.dimension_value_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM public.dimension_values d WHERE d.id = NEW.dimension_value_id AND d.company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'cash_forecast_rows: dimension value % belongs to another company', NEW.dimension_value_id
      USING ERRCODE = '23503';
  END IF;
  RETURN NEW;
END;
$$;
