CREATE FUNCTION public.webhooks_sync_event_types() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.event_types IS NULL OR cardinality(NEW.event_types) = 0 THEN
    NEW.event_types := ARRAY[NEW.event_type];
  ELSIF TG_OP = 'UPDATE'
        AND NEW.event_type IS DISTINCT FROM OLD.event_type
        AND NEW.event_types IS NOT DISTINCT FROM OLD.event_types THEN
    NEW.event_types := ARRAY[NEW.event_type];
  END IF;

  IF NEW.event_type IS NULL THEN
    NEW.event_type := NEW.event_types[1];
  ELSIF TG_OP = 'UPDATE'
        AND NEW.event_types IS DISTINCT FROM OLD.event_types
        AND NEW.event_type IS NOT DISTINCT FROM OLD.event_type
        AND NOT (NEW.event_type = ANY (NEW.event_types)) THEN
    NEW.event_type := NEW.event_types[1];
  END IF;

  RETURN NEW;
END;
$$;
