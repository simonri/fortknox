CREATE FUNCTION public.prune_event_outbox(p_done_retention interval DEFAULT '7 days'::interval, p_dead_retention interval DEFAULT '30 days'::interval, p_limit integer DEFAULT 10000) RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_count integer;
BEGIN
  IF p_done_retention IS NULL OR p_done_retention < interval '1 hour'
     OR p_dead_retention IS NULL OR p_dead_retention < p_done_retention THEN
    RAISE EXCEPTION 'retention must be at least one hour, dead at least as long as done'
      USING ERRCODE = 'invalid_parameter_value';
  END IF;
  IF p_limit IS NULL OR p_limit < 1 OR p_limit > 100000 THEN
    RAISE EXCEPTION 'p_limit must be between 1 and 100000' USING ERRCODE = 'invalid_parameter_value';
  END IF;

  DELETE FROM public.event_outbox o
   WHERE o.id IN (
     SELECT x.id
       FROM public.event_outbox x
      WHERE x.created_at < now() - p_done_retention
        AND NOT EXISTS (
          SELECT 1 FROM public.event_deliveries d
           WHERE d.outbox_id = x.id
             AND (d.status IN ('pending', 'claimed')
                  OR (d.status = 'dead' AND x.created_at >= now() - p_dead_retention))
        )
      ORDER BY x.created_at
      LIMIT p_limit
   );
  GET DIAGNOSTICS v_count = ROW_COUNT;
  RETURN v_count;
END;
$$;
