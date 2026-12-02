CREATE FUNCTION public.guard_collection_connection_lifecycle() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_open integer;
  v_payments integer;
  v_settlements integer;
BEGIN
  IF OLD.state = 'disconnected' AND NEW.state <> 'disconnected' THEN
    RAISE EXCEPTION 'An ended collections connection cannot be reopened; start a new activation'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.company_id <> OLD.company_id OR NEW.route <> OLD.route THEN
    RAISE EXCEPTION 'A collections connection keeps its company and route'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.state = 'disconnected' AND OLD.state <> 'disconnected' THEN
    SELECT o.open_cases, o.unbooked_collected_payments, o.unbooked_settlements
      INTO v_open, v_payments, v_settlements
      FROM public.collection_obligation_counts(NEW.company_id) o;
    IF COALESCE(v_open, 0) + COALESCE(v_payments, 0) + COALESCE(v_settlements, 0) > 0 THEN
      RAISE EXCEPTION 'COLLECTIONS_DISCONNECT_BLOCKED: % open cases, % unbooked collected payments, % unbooked settlements',
        v_open, v_payments, v_settlements
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END;
$$;
