CREATE FUNCTION public.signing_signer_private_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
       AND public.signing_in_sandbox_teardown(OLD.company_id) THEN
      RETURN OLD;
    END IF;
    IF OLD.signature_xml IS NOT NULL THEN
      RAISE EXCEPTION 'SIGNING_SIGNATURE_DELETE_BLOCKED: a signature is evidence and is never deleted'
        USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN OLD;
  END IF;

  IF NEW.signer_id IS DISTINCT FROM OLD.signer_id OR NEW.company_id IS DISTINCT FROM OLD.company_id THEN
    RAISE EXCEPTION 'SIGNING_SIGNER_FROZEN: private signer data stays with its signer'
      USING ERRCODE = 'restrict_violation';
  END IF;
  IF OLD.signature_xml IS NOT NULL AND to_jsonb(NEW) IS DISTINCT FROM to_jsonb(OLD) THEN
    RAISE EXCEPTION 'SIGNING_SIGNER_FINAL: a recorded signature never changes'
      USING ERRCODE = 'restrict_violation';
  END IF;
  IF NEW.signature_xml IS NOT NULL
     AND current_setting('gnubok.recording_signature', true) IS DISTINCT FROM NEW.signer_id::text THEN
    RAISE EXCEPTION 'SIGNING_SIGNATURE_RPC_ONLY: a signature is recorded through record_signing_signature'
      USING ERRCODE = 'restrict_violation';
  END IF;
  RETURN NEW;
END;
$$;
