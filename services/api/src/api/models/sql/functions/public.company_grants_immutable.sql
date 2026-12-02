CREATE FUNCTION public.company_grants_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_revocation text[] := ARRAY['revoked_at', 'revoked_by', 'revoked_reason', 'revoked_pending_operation_id', 'updated_at'];
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF EXISTS (SELECT 1 FROM public.companies WHERE id = OLD.company_id) THEN
      RAISE EXCEPTION 'company_grants: a grant is never deleted, revoke it instead' USING ERRCODE = '42501';
    END IF;
    RETURN OLD;
  END IF;
  IF (to_jsonb(NEW) - v_revocation) IS DISTINCT FROM (to_jsonb(OLD) - v_revocation) THEN
    RAISE EXCEPTION 'company_grants: a grant is a dated rule, change it with a new version, never in place' USING ERRCODE = '42501';
  END IF;
  IF OLD.revoked_at IS NOT NULL AND (
       NEW.revoked_at IS DISTINCT FROM OLD.revoked_at
    OR NEW.revoked_by IS DISTINCT FROM OLD.revoked_by
    OR NEW.revoked_reason IS DISTINCT FROM OLD.revoked_reason
    OR NEW.revoked_pending_operation_id IS DISTINCT FROM OLD.revoked_pending_operation_id) THEN
    RAISE EXCEPTION 'company_grants: a revoked grant stays revoked' USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END;
$$;
