CREATE FUNCTION public.set_known_default_vat_rate() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.default_vat_rate IS NULL THEN
    NEW.default_vat_rate := CASE NEW.account_number
      WHEN '3001' THEN 0.25
      WHEN '3002' THEN 0.12
      WHEN '3003' THEN 0.06
      WHEN '3004' THEN 0     -- momsfri forsaljning
      WHEN '3740' THEN 0     -- oresavrundning, never carries moms
      ELSE NULL
    END;
  END IF;
  RETURN NEW;
END;
$$;
