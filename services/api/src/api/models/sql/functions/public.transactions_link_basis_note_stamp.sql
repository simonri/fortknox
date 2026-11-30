CREATE FUNCTION public.transactions_link_basis_note_stamp() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF NEW.journal_entry_id IS DISTINCT FROM OLD.journal_entry_id THEN
    PERFORM pg_catalog.set_config('accounted.link_basis_stamped_row', NEW.id::text, true);
  END IF;
  RETURN NEW;
END;
$$;
