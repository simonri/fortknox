CREATE FUNCTION public.transactions_link_basis_follows_link() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF NEW.journal_entry_id IS NOT DISTINCT FROM OLD.journal_entry_id THEN
    RETURN NEW;
  END IF;
  -- The same UPDATE stamped this row's basis: keep what it set.
  IF pg_catalog.current_setting('accounted.link_basis_stamped_row', true) = NEW.id::text THEN
    PERFORM pg_catalog.set_config('accounted.link_basis_stamped_row', '', true);
    RETURN NEW;
  END IF;
  IF OLD.link_basis IS NULL AND OLD.link_evidence IS NULL THEN
    RETURN NEW;
  END IF;
  IF NEW.journal_entry_id IS NOT NULL
     AND OLD.journal_entry_id IS NOT NULL
     AND EXISTS (
       SELECT 1
       FROM public.journal_entries je
       WHERE (je.id = NEW.journal_entry_id AND je.correction_of_id = OLD.journal_entry_id)
          OR (je.id = OLD.journal_entry_id AND je.correction_of_id = NEW.journal_entry_id)
     ) THEN
    RETURN NEW;
  END IF;
  NEW.link_basis := NULL;
  NEW.link_evidence := NULL;
  RETURN NEW;
END;
$$;
