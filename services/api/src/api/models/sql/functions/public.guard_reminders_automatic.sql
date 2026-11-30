CREATE FUNCTION public.guard_reminders_automatic() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.send_invoice_reminders IS NOT TRUE THEN
    NEW.reminders_automatic_at := NULL;
    NEW.reminders_automatic_by := NULL;
  ELSIF current_user IN ('authenticated', 'anon') OR COALESCE((CASE WHEN app.current_user_id() IS NOT NULL THEN 'authenticated' END), '') IN ('authenticated', 'anon') THEN
    -- A member's write never moves it: only Accounted, after the clean batches.
    IF TG_OP = 'UPDATE' THEN
      NEW.reminders_automatic_at := OLD.reminders_automatic_at;
      NEW.reminders_automatic_by := OLD.reminders_automatic_by;
    ELSE
      NEW.reminders_automatic_at := NULL;
      NEW.reminders_automatic_by := NULL;
    END IF;
  END IF;
  RETURN NEW;
END;
$$;
