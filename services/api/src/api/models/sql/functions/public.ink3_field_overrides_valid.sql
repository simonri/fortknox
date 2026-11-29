CREATE FUNCTION public.ink3_field_overrides_valid(p_overrides jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog'
    AS $_$
  SELECT CASE
    WHEN jsonb_typeof(p_overrides) IS DISTINCT FROM 'object' THEN false
    ELSE (SELECT count(*) FROM jsonb_object_keys(p_overrides)) <= 300
      AND NOT EXISTS (
        SELECT 1
          FROM jsonb_each(p_overrides) AS e
         WHERE e.key !~ '^[0-9]{4}$'
            OR NOT CASE jsonb_typeof(e.value)
                 WHEN 'number' THEN
                   (e.value::text)::numeric = trunc((e.value::text)::numeric)
                   AND abs((e.value::text)::numeric) <= 999999999999
                 WHEN 'boolean' THEN true
                 WHEN 'string' THEN length(e.value #>> '{}') BETWEEN 1 AND 36
                 ELSE false
               END
      )
  END
$_$;
