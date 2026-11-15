CREATE FUNCTION public.enforce_journal_entry_insert_shape() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  -- Direct PostgREST statement (current_user is the end-user role). Inside a
  -- SECURITY DEFINER RPC current_user is the definer, so the engine's
  -- sanctioned writers are not affected.
  IF current_user NOT IN ('anon', 'authenticated') THEN
    RETURN NEW;
  END IF;

  IF NEW.status IS DISTINCT FROM 'draft'
     OR NEW.committed_at IS NOT NULL
     OR NEW.commit_method IS NOT NULL THEN
    RAISE EXCEPTION 'journal_entries: direct inserts must be drafts; post through commit_journal_entry'
      USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END;
$$;
