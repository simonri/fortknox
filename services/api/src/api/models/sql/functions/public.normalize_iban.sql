CREATE FUNCTION public.normalize_iban(p_iban text) RETURNS text
    LANGUAGE sql IMMUTABLE
    SET search_path TO ''
    AS $$
  SELECT nullif(upper(regexp_replace(p_iban, '\s', '', 'g')), '')
$$;
