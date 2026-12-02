CREATE FUNCTION public.share_register_events_validate() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  PERFORM count(*) FROM public.share_register_replay(NEW.company_id, NULL);
  RETURN NULL;
END;
$$;
