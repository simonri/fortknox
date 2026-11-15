CREATE FUNCTION public.stamp_journal_entry_committed_by() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    -- Only a trusted writer can insert a non-draft (enforce_journal_entry_insert_shape).
    IF NEW.status = 'draft' THEN
      NEW.committed_by := NULL;
    END IF;
    RETURN NEW;
  END IF;

  IF OLD.status = 'draft' THEN
    IF NEW.status = 'posted' THEN
      -- Same trust split as commit_journal_entry: a JWT caller is app.current_user_id(),
      -- a trusted backend posts on behalf of the entry's user.
      IF public.jwt_caller_is_end_user() THEN
        NEW.committed_by := app.current_user_id();
      ELSE
        NEW.committed_by := coalesce(app.current_user_id(), NEW.user_id);
      END IF;
    ELSE
      NEW.committed_by := NULL;
    END IF;
  ELSE
    NEW.committed_by := OLD.committed_by;
  END IF;
  RETURN NEW;
END;
$$;
