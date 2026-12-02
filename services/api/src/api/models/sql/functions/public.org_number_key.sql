CREATE FUNCTION public.org_number_key(raw text) RETURNS text
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    AS $_$
  SELECT substring(
    regexp_replace(regexp_replace(raw, '[[:space:]-]', '', 'g'), '^([0-9]{6})\+([0-9]{4})$', '\1\2')
    FROM '^(?:16|18|19|20)?([0-9]{10})$'
  )
$_$;
