CREATE FUNCTION public.enforce_webhook_delivery_immutability() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF OLD.status IN ('delivered', 'dead') THEN
    RAISE EXCEPTION 'webhook_deliveries row in terminal status (%) is immutable', OLD.status
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
