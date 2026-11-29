CREATE FUNCTION public.booking_review_rules_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_revocation text[] := ARRAY['revoked_at', 'revoked_by', 'revoked_reason', 'updated_at'];
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF EXISTS (SELECT 1 FROM public.companies WHERE id = OLD.company_id) THEN
      RAISE EXCEPTION 'booking_review_rules: a rule is never deleted, archive it instead' USING ERRCODE = '42501';
    END IF;
    RETURN OLD;
  END IF;
  IF (to_jsonb(NEW) - v_revocation) IS DISTINCT FROM (to_jsonb(OLD) - v_revocation) THEN
    RAISE EXCEPTION 'booking_review_rules: a rule is dated, change it with a new version, never in place' USING ERRCODE = '42501';
  END IF;
  IF OLD.revoked_at IS NOT NULL AND (
       NEW.revoked_at IS DISTINCT FROM OLD.revoked_at
    OR NEW.revoked_by IS DISTINCT FROM OLD.revoked_by
    OR NEW.revoked_reason IS DISTINCT FROM OLD.revoked_reason) THEN
    RAISE EXCEPTION 'booking_review_rules: an archived rule stays archived' USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END;
$$;
