CREATE FUNCTION public.block_migration_reset_source_mutation() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_old_company_id uuid;
  v_new_company_id uuid;
  v_revoke_columns text[] := ARRAY['status', 'session_id', 'authorization_id', 'oauth_state', 'accounts_data', 'updated_at'];
BEGIN
  IF TG_OP IN ('UPDATE', 'DELETE') THEN
    v_old_company_id := OLD.company_id;
  END IF;
  IF TG_OP IN ('INSERT', 'UPDATE') THEN
    v_new_company_id := NEW.company_id;
  END IF;

  IF EXISTS (
    SELECT 1
    FROM public.company_migration_resets
    WHERE source_company_id IN (v_old_company_id, v_new_company_id)
  ) THEN
    IF TG_TABLE_NAME = 'bank_connections' AND TG_OP = 'UPDATE' THEN
      IF NEW.status = 'revoked'
         AND NEW.session_id IS NULL
         AND NEW.authorization_id IS NULL
         AND NEW.oauth_state IS NULL
         AND NEW.accounts_data IS NULL
         AND (OLD.status IS DISTINCT FROM 'revoked'
              OR OLD.session_id IS NOT NULL
              OR OLD.authorization_id IS NOT NULL
              OR OLD.oauth_state IS NOT NULL
              OR OLD.accounts_data IS NOT NULL)
         AND (to_jsonb(NEW) - v_revoke_columns) = (to_jsonb(OLD) - v_revoke_columns)
      THEN
        RETURN NEW;
      END IF;
    END IF;

    RAISE EXCEPTION 'Archived migration reset source records are immutable';
  END IF;

  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  RETURN NEW;
END;
$$;
