CREATE FUNCTION public.signing_requests_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    -- The flag is read here too, not only in the helper: the teardown
    -- coverage test (sandbox-teardown-coverage.pg.test.ts) reads each guard's
    -- own body for it.
    IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
       AND public.signing_in_sandbox_teardown(OLD.company_id) THEN
      RETURN OLD;
    END IF;
    IF EXISTS (SELECT 1 FROM public.signing_request_signers s
                WHERE s.signing_request_id = OLD.id AND s.status = 'signed') THEN
      RAISE EXCEPTION 'SIGNING_REQUEST_DELETE_BLOCKED: a request someone signed is evidence and is never deleted'
        USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN OLD;
  END IF;

  -- What the request is never changes.
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.company_id IS DISTINCT FROM OLD.company_id
     OR NEW.created_by IS DISTINCT FROM OLD.created_by
     OR NEW.created_via IS DISTINCT FROM OLD.created_via
     OR NEW.document_id IS DISTINCT FROM OLD.document_id
     OR NEW.document_sha256 IS DISTINCT FROM OLD.document_sha256
     OR NEW.title IS DISTINCT FROM OLD.title
     OR NEW.message IS DISTINCT FROM OLD.message
     OR NEW.annual_report_version_id IS DISTINCT FROM OLD.annual_report_version_id
     OR NEW.expires_at IS DISTINCT FROM OLD.expires_at
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'SIGNING_REQUEST_FROZEN: the document, hash, text and expiry of a signing request never change'
      USING ERRCODE = 'restrict_violation';
  END IF;

  IF OLD.status = 'open' THEN
    RETURN NEW;
  END IF;

  -- A closed request takes one more change: the sealed copies, once.
  IF NEW.status IS DISTINCT FROM OLD.status
     OR NEW.completed_at IS DISTINCT FROM OLD.completed_at
     OR NEW.declined_at IS DISTINCT FROM OLD.declined_at
     OR NEW.cancelled_at IS DISTINCT FROM OLD.cancelled_at
     OR (OLD.signed_document_id IS NOT NULL AND NEW.signed_document_id IS DISTINCT FROM OLD.signed_document_id)
     OR (OLD.evidence_document_id IS NOT NULL AND NEW.evidence_document_id IS DISTINCT FROM OLD.evidence_document_id) THEN
    RAISE EXCEPTION 'SIGNING_REQUEST_CLOSED: a closed signing request only takes its sealed copies, once'
      USING ERRCODE = 'restrict_violation';
  END IF;
  RETURN NEW;
END;
$$;
