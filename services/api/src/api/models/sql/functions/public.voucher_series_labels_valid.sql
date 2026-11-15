CREATE FUNCTION public.voucher_series_labels_valid(labels jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE STRICT
    SET search_path TO ''
    AS $_$
  SELECT jsonb_typeof(labels) = 'object'
    AND NOT EXISTS (
      SELECT 1
      FROM jsonb_each(labels) AS entry(key, value)
      WHERE entry.key !~ '^[A-Z]$'
         OR jsonb_typeof(entry.value) <> 'string'
         OR length(btrim(entry.value #>> '{}')) < 1
         OR length(entry.value #>> '{}') > 40
    );
$_$;
