CREATE FUNCTION public.categorization_templates_sync_mode() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NOT NEW.is_active THEN
      NEW.mode := 'paused';
    END IF;
    IF NEW.mode = 'paused' THEN
      NEW.is_active := false;
      NEW.paused_at := COALESCE(NEW.paused_at, now());
    END IF;
    RETURN NEW;
  END IF;

  -- UPDATE: the side that changed wins. is_active is what the engine reads.
  IF NEW.is_active IS DISTINCT FROM OLD.is_active THEN
    IF NEW.is_active THEN
      IF NEW.mode = 'paused' THEN
        NEW.mode := 'propose';
      END IF;
      NEW.paused_at := NULL;
    ELSE
      NEW.mode := 'paused';
      NEW.paused_at := COALESCE(NEW.paused_at, now());
    END IF;
  ELSIF NEW.mode IS DISTINCT FROM OLD.mode THEN
    NEW.is_active := (NEW.mode <> 'paused');
    NEW.paused_at := CASE WHEN NEW.mode = 'paused' THEN COALESCE(NEW.paused_at, now()) ELSE NULL END;
  END IF;
  RETURN NEW;
END;
$$;
