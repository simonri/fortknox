CREATE FUNCTION public.block_migration_reset_source_journal_line_mutation() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_old_entry_id uuid;
  v_new_entry_id uuid;
BEGIN
  IF TG_OP IN ('UPDATE', 'DELETE') THEN
    v_old_entry_id := OLD.journal_entry_id;
  END IF;
  IF TG_OP IN ('INSERT', 'UPDATE') THEN
    v_new_entry_id := NEW.journal_entry_id;
  END IF;

  IF EXISTS (
    SELECT 1
    FROM public.journal_entries entry
    JOIN public.company_migration_resets reset
      ON reset.source_company_id = entry.company_id
    WHERE entry.id IN (v_old_entry_id, v_new_entry_id)
  ) THEN
    RAISE EXCEPTION 'Archived migration reset source records are immutable';
  END IF;

  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  RETURN NEW;
END;
$$;
