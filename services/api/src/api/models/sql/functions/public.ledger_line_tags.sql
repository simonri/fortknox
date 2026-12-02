CREATE FUNCTION public.ledger_line_tags(p_dimensions jsonb) RETURNS jsonb
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    SET search_path TO ''
    AS $$
  SELECT jsonb_object_agg(d.key, d.value)
  FROM jsonb_each(CASE WHEN jsonb_typeof(p_dimensions) = 'object' THEN p_dimensions ELSE '{}'::jsonb END) d
  WHERE jsonb_typeof(d.value) = 'string'
$$;
