CREATE FUNCTION public.record_collection_connection_event() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'UPDATE'
     AND NEW.state IS NOT DISTINCT FROM OLD.state
     AND NEW.sub_status IS NOT DISTINCT FROM OLD.sub_status
     AND NEW.health IS NOT DISTINCT FROM OLD.health THEN
    RETURN NEW;
  END IF;
  INSERT INTO public.collection_connection_events
    (company_id, connection_id, from_state, to_state, sub_status, health, reason, actor_user_id)
  VALUES (
    NEW.company_id,
    NEW.id,
    CASE WHEN TG_OP = 'UPDATE' THEN OLD.state END,
    NEW.state,
    NEW.sub_status,
    NEW.health,
    CASE WHEN NEW.health IN ('degraded', 'action_required') THEN NEW.health_cause END,
    NEW.user_id
  );
  RETURN NEW;
END;
$$;
