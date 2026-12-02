CREATE FUNCTION public.ink3_account_treatments_valid(p_treatments jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog'
    AS $_$
  SELECT CASE
    WHEN jsonb_typeof(p_treatments) IS DISTINCT FROM 'object' THEN false
    ELSE (SELECT count(*) FROM jsonb_object_keys(p_treatments)) <= 2000
      AND NOT EXISTS (
        SELECT 1
          FROM jsonb_each(p_treatments) AS e
         WHERE e.key !~ '^[3-8][0-9]{3}$'
            OR jsonb_typeof(e.value) IS DISTINCT FROM 'string'
            OR (e.value #>> '{}') NOT IN ('exempt', 'taxable', 'shared')
      )
  END
$_$;
