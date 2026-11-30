CREATE FUNCTION public.event_log_append_only() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF OLD.personal_details_removed_at IS NULL
     AND NEW.personal_details_removed_at IS NOT NULL
     AND (to_jsonb(NEW) - 'personal_details_removed_at') = (to_jsonb(OLD) - 'personal_details_removed_at')
  THEN
    NEW.data := public.event_data_without_personal_details(OLD.data);
    RETURN NEW;
  END IF;

  RAISE EXCEPTION 'event_log rows cannot be modified; the one change allowed is setting personal_details_removed_at'
    USING ERRCODE = 'check_violation';
END;
$$;
