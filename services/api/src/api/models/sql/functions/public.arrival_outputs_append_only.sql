CREATE FUNCTION public.arrival_outputs_append_only() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
  IF TG_OP = 'DELETE'
     AND NOT EXISTS (SELECT 1 FROM public.arrivals a WHERE a.id = OLD.arrival_id) THEN
    RETURN OLD;
  END IF;
  RAISE EXCEPTION 'arrival_outputs is append-only: rows cannot be changed or deleted'
    USING ERRCODE = 'restrict_violation';
END;
$$;
