CREATE FUNCTION public.event_outbox_shadow_counts(p_since timestamp with time zone, p_until timestamp with time zone DEFAULT now()) RETURNS TABLE(hour timestamp with time zone, consumer_id text, event_type text, enqueued bigint, inline_ok bigint, inline_failed bigint, not_subscribed bigint, done bigint, open bigint, dead bigint, max_attempts integer)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT date_trunc('hour', o.created_at) AS hour,
         d.consumer_id,
         o.event_type,
         count(*) AS enqueued,
         count(*) FILTER (WHERE d.inline_result = 'ok') AS inline_ok,
         count(*) FILTER (WHERE d.inline_result = 'failed') AS inline_failed,
         count(*) FILTER (WHERE d.inline_result = 'not_subscribed') AS not_subscribed,
         count(*) FILTER (WHERE d.status = 'done') AS done,
         count(*) FILTER (WHERE d.status IN ('pending', 'claimed')) AS open,
         count(*) FILTER (WHERE d.status = 'dead') AS dead,
         max(d.attempts) AS max_attempts
    FROM public.event_outbox o
    JOIN public.event_deliveries d ON d.outbox_id = o.id
   WHERE o.created_at >= p_since
     AND o.created_at < p_until
   GROUP BY 1, 2, 3
   ORDER BY 1, 2, 3
$$;
