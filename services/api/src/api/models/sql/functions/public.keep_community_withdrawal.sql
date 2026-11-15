CREATE FUNCTION public.keep_community_withdrawal() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $$
BEGIN
  IF OLD.trigger_signals ? 'withdrawn_at' THEN
    NEW.trigger_signals := (NEW.trigger_signals - 'approved_sha') || jsonb_build_object('withdrawn_at', OLD.trigger_signals->'withdrawn_at');
    NEW.mcp_exposed := false;
  END IF;
  RETURN NEW;
END;
$$;
