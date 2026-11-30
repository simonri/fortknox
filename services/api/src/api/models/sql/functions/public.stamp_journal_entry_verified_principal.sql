CREATE FUNCTION public.stamp_journal_entry_verified_principal() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_role text;
  v_uid  uuid;
BEGIN
  IF TG_OP = 'UPDATE' THEN
    -- Frozen once the row has left draft (posted, reversed, cancelled).
    IF OLD.status IS DISTINCT FROM 'draft' THEN
      NEW.committed_auth_role := OLD.committed_auth_role;
      NEW.committed_auth_uid := OLD.committed_auth_uid;
      RETURN NEW;
    END IF;
    -- A draft that stays a draft or is cancelled was committed by no one.
    IF NEW.status IS DISTINCT FROM 'posted' THEN
      NEW.committed_auth_role := NULL;
      NEW.committed_auth_uid := NULL;
      RETURN NEW;
    END IF;
  ELSIF NEW.status IS NOT DISTINCT FROM 'draft' THEN
    NEW.committed_auth_role := NULL;
    NEW.committed_auth_uid := NULL;
    RETURN NEW;
  END IF;

  -- The commit. Record-only: a lookup that fails leaves NULL and the commit
  -- goes on. PL/pgSQL keeps a variable assigned before the error, so a role
  -- already read survives a failing app.current_user_id().
  BEGIN
    v_role := nullif(current_setting('role', true), '');
    IF v_role IS NULL OR v_role = 'none' THEN
      v_role := session_user::text;
    END IF;
    v_uid := app.current_user_id();
  EXCEPTION WHEN OTHERS THEN
    NULL;
  END;

  NEW.committed_auth_role := v_role;
  NEW.committed_auth_uid := v_uid;
  RETURN NEW;
END;
$$;
