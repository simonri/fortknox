CREATE FUNCTION public.canonical_party_id(p_party_id uuid) RETURNS uuid
    LANGUAGE sql STABLE
    SET search_path TO 'public'
    AS $$
  WITH RECURSIVE chain AS (
    SELECT p.id, p.merged_into, 1 AS depth
    FROM public.parties p WHERE p.id = p_party_id
    UNION ALL
    SELECT p.id, p.merged_into, c.depth + 1
    FROM chain c JOIN public.parties p ON p.id = c.merged_into
    WHERE c.merged_into IS NOT NULL AND c.depth < 16
  )
  SELECT id FROM chain ORDER BY depth DESC LIMIT 1;
$$;
