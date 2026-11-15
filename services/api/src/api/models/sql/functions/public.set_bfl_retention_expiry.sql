CREATE FUNCTION public.set_bfl_retention_expiry() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  NEW.retention_expires_at := make_date(
    extract(year FROM NEW.period_end)::integer + 8,
    1,
    1
  );
  RETURN NEW;
END;
$$;
