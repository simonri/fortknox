CREATE FUNCTION public.company_inboxes_previous_follow_active() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
  UPDATE public.company_inboxes
  SET company_id = NEW.company_id
  WHERE company_id = OLD.company_id
    AND status = 'previous';
  RETURN NULL;
END;
$$;
