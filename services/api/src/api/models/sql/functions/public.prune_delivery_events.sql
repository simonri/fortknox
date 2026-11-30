CREATE FUNCTION public.prune_delivery_events(p_before timestamp with time zone, p_limit integer DEFAULT 20000) RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_types text[];
  v_count integer;
BEGIN
  IF p_before IS NULL OR p_before > now() - interval '1 day' THEN
    RAISE EXCEPTION 'p_before must be at least a day in the past' USING ERRCODE = 'invalid_parameter_value';
  END IF;
  IF p_limit IS NULL OR p_limit < 1 OR p_limit > 100000 THEN
    RAISE EXCEPTION 'p_limit must be between 1 and 100000' USING ERRCODE = 'invalid_parameter_value';
  END IF;

  WITH RECURSIVE t AS (
    (SELECT e.event_type FROM public.event_log e ORDER BY e.event_type LIMIT 1)
    UNION ALL
    SELECT (SELECT e.event_type FROM public.event_log e WHERE e.event_type > t.event_type ORDER BY e.event_type LIMIT 1)
      FROM t
     WHERE t.event_type IS NOT NULL
  )
  SELECT array_agg(t.event_type) INTO v_types
    FROM t
   WHERE t.event_type IS NOT NULL
     AND t.event_type NOT LIKE 'mcp.%'
     AND t.event_type NOT LIKE 'agent.%';

  IF v_types IS NULL THEN
    RETURN 0;
  END IF;

  DELETE FROM public.event_log
   WHERE sequence IN (
     SELECT e.sequence
       FROM public.event_log e
      WHERE e.event_type = ANY (v_types)
        AND e.created_at < p_before
      LIMIT p_limit
   );
  GET DIAGNOSTICS v_count = ROW_COUNT;
  RETURN v_count;
END;
$$;
