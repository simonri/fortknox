CREATE FUNCTION public.invoice_number_value_key(p_number text) RETURNS text
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    SET search_path TO ''
    AS $_$
  SELECT pg_catalog.regexp_replace(p_number, '0*([0-9]+)$', '\1')
$_$;
