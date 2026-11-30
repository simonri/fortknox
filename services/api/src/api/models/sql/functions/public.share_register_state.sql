CREATE FUNCTION public.share_register_state(p_company_id uuid, p_as_of date DEFAULT NULL::date) RETURNS TABLE(share_class_id uuid, party_id uuid, range_start bigint, range_end bigint, share_count bigint)
    LANGUAGE sql STABLE
    SET search_path TO 'public'
    AS $$
  WITH ranges AS (
    SELECT s.share_class_id, s.party_id, s.range_start, s.range_end,
           CASE WHEN lag(s.range_end) OVER w = s.range_start - 1
                 AND lag(s.party_id) OVER w = s.party_id
                 AND lag(s.share_class_id) OVER w = s.share_class_id
                THEN 0 ELSE 1 END AS starts_group
      FROM public.share_register_replay(p_company_id, p_as_of) s
    WINDOW w AS (ORDER BY s.range_start)
  ), grouped AS (
    SELECT r.*, sum(r.starts_group) OVER (ORDER BY r.range_start) AS grp FROM ranges r
  )
  SELECT g.share_class_id, g.party_id, min(g.range_start), max(g.range_end), max(g.range_end) - min(g.range_start) + 1
    FROM grouped g
   GROUP BY g.grp, g.share_class_id, g.party_id
   ORDER BY min(g.range_start);
$$;
