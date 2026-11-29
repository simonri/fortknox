CREATE FUNCTION public.request_trace_id() RETURNS text
    LANGUAGE sql STABLE
    SET search_path TO ''
    AS $$
  SELECT substring(
    current_setting('request.headers', true)
    FROM '"x-accounted-trace"\s*:\s*"([0-9a-f]{32})"'
  )
$$;
