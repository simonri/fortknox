CREATE FUNCTION public.enforce_peppol_append_only() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'public'
    AS $$
BEGIN
  RAISE EXCEPTION 'Peppol audit records are append-only'
    USING ERRCODE = '23514';
END;
$$;
