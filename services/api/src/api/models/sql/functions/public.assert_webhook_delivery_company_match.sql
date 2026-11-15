CREATE FUNCTION public.assert_webhook_delivery_company_match() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  parent_company_id uuid;
BEGIN
  IF NEW.webhook_id IS NULL THEN
    RETURN NEW;
  END IF;

  SELECT company_id INTO parent_company_id
    FROM public.webhooks
    WHERE id = NEW.webhook_id;

  IF parent_company_id IS NULL THEN
    -- The webhook row doesn't exist. Either the FK will fail (if it's
    -- a real bad reference) or this is a race; let the FK constraint
    -- surface the error rather than masking it here.
    RETURN NEW;
  END IF;

  IF NEW.company_id IS DISTINCT FROM parent_company_id THEN
    RAISE EXCEPTION
      'webhook_deliveries.company_id (%) does not match parent webhooks.company_id (%) for webhook_id %',
      NEW.company_id, parent_company_id, NEW.webhook_id
      USING ERRCODE = 'check_violation';
  END IF;

  RETURN NEW;
END;
$$;
