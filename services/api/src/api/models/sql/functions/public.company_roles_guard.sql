CREATE FUNCTION public.company_roles_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF pg_trigger_depth() > 1 OR current_setting('gnubok.allow_delete', true) = 'true' THEN
      RETURN OLD;
    END IF;
    RAISE EXCEPTION 'COMPANY_ROLE_APPEND_ONLY: a role is end-dated, never deleted'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.company_id IS DISTINCT FROM OLD.company_id
     OR NEW.party_id IS DISTINCT FROM OLD.party_id
     OR NEW.role IS DISTINCT FROM OLD.role
     OR NEW.valid_from IS DISTINCT FROM OLD.valid_from
     OR NEW.source IS DISTINCT FROM OLD.source
     OR NEW.decision_id IS DISTINCT FROM OLD.decision_id
     OR NEW.created_by IS DISTINCT FROM OLD.created_by
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'COMPANY_ROLE_APPEND_ONLY: only the end date, registration date and details of a role change'
      USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.valid_to IS NOT NULL AND NEW.valid_to IS DISTINCT FROM OLD.valid_to THEN
    RAISE EXCEPTION 'COMPANY_ROLE_ALREADY_ENDED: the role has already ended'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
