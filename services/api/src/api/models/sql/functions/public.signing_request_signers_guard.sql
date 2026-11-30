CREATE FUNCTION public.signing_request_signers_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
       AND public.signing_in_sandbox_teardown(OLD.company_id) THEN
      RETURN OLD;
    END IF;
    IF OLD.status = 'signed' THEN
      RAISE EXCEPTION 'SIGNING_SIGNER_DELETE_BLOCKED: a signature is evidence and is never deleted'
        USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN OLD;
  END IF;

  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.company_id IS DISTINCT FROM OLD.company_id
     OR NEW.signing_request_id IS DISTINCT FROM OLD.signing_request_id
     OR NEW.position IS DISTINCT FROM OLD.position
     OR NEW.name IS DISTINCT FROM OLD.name
     OR NEW.role_label IS DISTINCT FROM OLD.role_label
     OR NEW.user_id IS DISTINCT FROM OLD.user_id
     OR NEW.lock_kind IS DISTINCT FROM OLD.lock_kind
     OR NEW.annual_report_signature_id IS DISTINCT FROM OLD.annual_report_signature_id
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'SIGNING_SIGNER_FROZEN: who a signer is never changes'
      USING ERRCODE = 'restrict_violation';
  END IF;

  -- Signed or declined: the whole row is frozen.
  IF OLD.status IN ('signed', 'declined') AND to_jsonb(NEW) IS DISTINCT FROM to_jsonb(OLD) THEN
    RAISE EXCEPTION 'SIGNING_SIGNER_FINAL: a signed or declined signer never changes'
      USING ERRCODE = 'restrict_violation';
  END IF;

  -- Only record_signing_signature makes a signature (it sets the flag below).
  IF NEW.status = 'signed' AND OLD.status <> 'signed'
     AND current_setting('gnubok.recording_signature', true) IS DISTINCT FROM NEW.id::text THEN
    RAISE EXCEPTION 'SIGNING_SIGNATURE_RPC_ONLY: a signature is recorded through record_signing_signature'
      USING ERRCODE = 'restrict_violation';
  END IF;
  RETURN NEW;
END;
$$;
