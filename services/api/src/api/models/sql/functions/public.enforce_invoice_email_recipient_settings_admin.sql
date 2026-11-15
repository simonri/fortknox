CREATE FUNCTION public.enforce_invoice_email_recipient_settings_admin() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'public'
    AS $$
BEGIN
  IF TG_OP = 'UPDATE'
    AND NEW.invoice_email_cc_addresses IS NOT DISTINCT FROM OLD.invoice_email_cc_addresses
    AND NEW.invoice_email_bcc_addresses IS NOT DISTINCT FROM OLD.invoice_email_bcc_addresses
  THEN
    RETURN NEW;
  END IF;

  IF TG_OP = 'INSERT'
    AND NEW.invoice_email_cc_addresses IS NULL
    AND NEW.invoice_email_bcc_addresses IS NULL
  THEN
    RETURN NEW;
  END IF;

  IF (CASE WHEN app.current_user_id() IS NOT NULL THEN 'authenticated' END) = 'service_role' OR app.current_user_id() IS NULL THEN
    RETURN NEW;
  END IF;

  IF NOT EXISTS (
    SELECT 1
    FROM public.company_members cm
    WHERE cm.company_id = NEW.company_id
      AND cm.user_id = app.current_user_id()
      AND cm.role IN ('owner', 'admin')
  ) THEN
    RAISE EXCEPTION 'owner or admin role required to change invoice email recipients'
      USING ERRCODE = '42501';
  END IF;

  RETURN NEW;
END;
$$;
