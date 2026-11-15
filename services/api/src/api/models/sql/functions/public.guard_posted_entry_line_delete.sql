CREATE FUNCTION public.guard_posted_entry_line_delete() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_status text;
  v_committed_at timestamptz;
BEGIN
  IF current_setting('gnubok.allow_delete', true) = 'true' THEN
    RETURN OLD;
  END IF;

  SELECT je.status, je.committed_at
    INTO v_status, v_committed_at
    FROM public.journal_entries je
   WHERE je.id = OLD.journal_entry_id;

  IF v_status = 'cancelled' AND v_committed_at IS NOT NULL THEN
    RAISE EXCEPTION 'Cannot delete lines of a cancelled journal entry that was posted (id: %). Its lines are retained accounting records.',
      OLD.journal_entry_id
      USING ERRCODE = '42501';
  END IF;

  RETURN OLD;
END;
$$;
