CREATE FUNCTION public.enforce_document_journal_entry_immutability() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF current_setting('gnubok.allow_delete', true) = 'true' THEN
    RETURN NEW;
  END IF;

  -- Correction relink: set ONLY by relink_documents_to_correction() after it
  -- has validated the correction chain. It moves journal_entry_id uuid -> uuid
  -- and clears journal_entry_line_id to NULL. Both are allowed only here, and
  -- only as long as journal_entry_id is not itself cleared (a NULL there would
  -- be a soft-delete bypass of BFL 7 kap 2 §).
  IF current_setting('gnubok.allow_correction_relink', true) = 'true'
     AND NEW.journal_entry_id IS NOT NULL THEN
    RETURN NEW;
  END IF;

  -- journal_entry_id: once set, cannot be cleared or re-pointed.
  IF OLD.journal_entry_id IS NOT NULL
     AND NEW.journal_entry_id IS DISTINCT FROM OLD.journal_entry_id THEN
    RAISE EXCEPTION
      'BFL_DOCUMENT_IMMUTABILITY: cannot clear or change journal_entry_id on document % once set (BFL 5 kap 6 §). Reverse the journal entry first.',
      OLD.id;
  END IF;

  -- journal_entry_line_id: same durability. Setting it from NULL -> uuid (a
  -- later, more precise link) stays allowed; clearing or re-pointing a set
  -- value is blocked, status-independent.
  IF OLD.journal_entry_line_id IS NOT NULL
     AND NEW.journal_entry_line_id IS DISTINCT FROM OLD.journal_entry_line_id THEN
    RAISE EXCEPTION
      'BFL_DOCUMENT_IMMUTABILITY: cannot clear or change journal_entry_line_id on document % once set (BFL 5 kap 6 §).',
      OLD.id;
  END IF;

  RETURN NEW;
END;
$$;
