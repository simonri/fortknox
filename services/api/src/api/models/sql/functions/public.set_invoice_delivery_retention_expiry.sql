CREATE FUNCTION public.set_invoice_delivery_retention_expiry() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.retention_expires_at IS NULL THEN
    SELECT COALESCE(
      (
        SELECT fp.retention_expires_at
        FROM public.fiscal_periods fp
        WHERE fp.company_id = i.company_id
          AND i.invoice_date BETWEEN fp.period_start AND fp.period_end
        ORDER BY fp.period_end DESC
        LIMIT 1
      ),
      make_date(extract(year FROM i.invoice_date)::integer + 8, 1, 1)
    )
    INTO NEW.retention_expires_at
    FROM public.invoices i
    WHERE i.id = NEW.invoice_id
      AND i.company_id = NEW.company_id;
  END IF;

  RETURN NEW;
END;
$$;
