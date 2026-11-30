CREATE FUNCTION public.normalize_org_number(raw text) RETURNS text
    LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE
    AS $$
DECLARE
  cleaned text := public.org_number_key(raw);
  total int := 0;
  dg int;
  i int;
BEGIN
  IF cleaned IS NULL THEN RETURN NULL; END IF;
  -- Luhn over the 10 digits, rightmost digit weight 1, then alternating 2/1.
  FOR i IN 1..10 LOOP
    dg := substr(reverse(cleaned), i, 1)::int;
    IF i % 2 = 0 THEN
      dg := dg * 2;
      IF dg > 9 THEN dg := dg - 9; END IF;
    END IF;
    total := total + dg;
  END LOOP;
  IF total % 10 <> 0 THEN RETURN NULL; END IF;
  RETURN cleaned;
END;
$$;
