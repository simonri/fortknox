CREATE FUNCTION public.stamp_reminders_enabled_at() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'UPDATE' AND NEW.send_invoice_reminders IS NOT DISTINCT FROM OLD.send_invoice_reminders THEN
    -- Only the toggle moves the stamp: a direct write cannot reach back
    -- into history.
    NEW.reminders_enabled_at := OLD.reminders_enabled_at;
  ELSIF NEW.send_invoice_reminders IS TRUE THEN
    NEW.reminders_enabled_at := now();
  ELSE
    NEW.reminders_enabled_at := NULL;
  END IF;
  RETURN NEW;
END;
$$;
