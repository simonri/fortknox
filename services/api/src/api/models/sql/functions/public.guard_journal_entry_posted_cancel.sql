CREATE FUNCTION public.guard_journal_entry_posted_cancel() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF current_setting('gnubok.allow_posted_cancel', true) IS DISTINCT FROM 'true' THEN
    RAISE EXCEPTION 'Cannot cancel a posted journal entry (id: %). Use a storno (reversal) instead; only cancel_orphaned_entry may void the orphan of a failed workflow.',
      OLD.id
      USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END;
$$;
