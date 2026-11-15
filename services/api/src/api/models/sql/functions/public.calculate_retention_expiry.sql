CREATE FUNCTION public.calculate_retention_expiry() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  NEW.retention_expires_at := NEW.period_end + INTERVAL '7 years';
  RETURN NEW;
END;
$$;
