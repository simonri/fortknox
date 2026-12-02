CREATE FUNCTION public.stockholm_today() RETURNS date
    LANGUAGE sql STABLE
    SET search_path TO ''
    AS $$
  SELECT (now() AT TIME ZONE 'Europe/Stockholm')::date
$$;
