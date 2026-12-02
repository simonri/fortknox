CREATE FUNCTION public.attest_project_attesters_valid(p_value jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO ''
    AS $_$
  SELECT jsonb_typeof(p_value) = 'object'
     AND (SELECT count(*) FROM jsonb_object_keys(p_value)) <= 500
     AND NOT EXISTS (
       SELECT 1 FROM jsonb_each(p_value) AS e(key, value)
        WHERE char_length(e.key) NOT BETWEEN 1 AND 40
           OR e.key ~ '["{}]'
           OR e.key <> regexp_replace(e.key, '^[[:space:]]+|[[:space:]]+$', '', 'g')
           OR jsonb_typeof(e.value) <> 'array'
           OR jsonb_array_length(e.value) NOT BETWEEN 1 AND 50
           OR EXISTS (
             SELECT 1 FROM jsonb_array_elements(e.value) AS a(id)
              WHERE jsonb_typeof(a.id) <> 'string'
                 OR (a.id #>> '{}') !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'))
$_$;
