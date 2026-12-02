CREATE FUNCTION public.event_outbox_async_counts(p_since timestamp with time zone, p_until timestamp with time zone DEFAULT now()) RETURNS TABLE(hour timestamp with time zone, consumer_id text, event_type text, enqueued bigint, processed bigint, open bigint, retrying bigint, dead bigint, retried bigint, max_attempts integer, latency_p50_seconds numeric, latency_p95_seconds numeric, latency_max_seconds numeric, oldest_open_seconds numeric)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT date_trunc('hour', o.created_at) AS hour,
         d.consumer_id,
         o.event_type,
         count(*) AS enqueued,
         count(*) FILTER (WHERE d.status = 'done') AS processed,
         count(*) FILTER (WHERE d.status IN ('pending', 'claimed')) AS open,
         count(*) FILTER (WHERE d.status IN ('pending', 'claimed') AND d.last_error IS NOT NULL) AS retrying,
         count(*) FILTER (WHERE d.status = 'dead') AS dead,
         count(*) FILTER (WHERE d.status = 'done' AND d.attempts > 1) AS retried,
         max(d.attempts) AS max_attempts,
         round((percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM d.done_at - o.created_at))
                  FILTER (WHERE d.status = 'done'))::numeric, 1) AS latency_p50_seconds,
         round((percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM d.done_at - o.created_at))
                  FILTER (WHERE d.status = 'done'))::numeric, 1) AS latency_p95_seconds,
         round(max(extract(epoch FROM d.done_at - o.created_at)) FILTER (WHERE d.status = 'done'), 1)
           AS latency_max_seconds,
         round(max(extract(epoch FROM now() - o.created_at)) FILTER (WHERE d.status IN ('pending', 'claimed')), 1)
           AS oldest_open_seconds
    FROM public.event_outbox o
    JOIN public.event_deliveries d ON d.outbox_id = o.id
   WHERE d.inline_result = 'deferred'
     AND o.created_at >= p_since
     AND o.created_at < p_until
   GROUP BY 1, 2, 3
   ORDER BY 1, 2, 3
$$;
