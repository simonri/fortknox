CREATE FUNCTION public.clear_potential_journal_entry_on_close() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.journal_entry_id IS NOT NULL OR NEW.is_ignored IS TRUE THEN
    NEW.potential_journal_entry_id := NULL;
    NEW.potential_match_method := NULL;
    NEW.potential_match_confidence := NULL;
  END IF;
  RETURN NEW;
END;
$$;
