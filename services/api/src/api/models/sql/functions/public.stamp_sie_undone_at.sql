CREATE FUNCTION public.stamp_sie_undone_at() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'UPDATE' AND NEW.job_state = 'undone' AND OLD.job_state IS DISTINCT FROM 'undone' THEN
    NEW.undone_at := clock_timestamp();
  ELSIF current_user IN ('anon', 'authenticated', 'service_role') THEN
    NEW.undone_at := CASE WHEN TG_OP = 'UPDATE' THEN OLD.undone_at END;
  END IF;
  RETURN NEW;
END;
$$;
