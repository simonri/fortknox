CREATE FUNCTION public.signing_private_consistency() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM public.signing_request_signers s
                  WHERE s.id = NEW.signer_id AND s.company_id = NEW.company_id) THEN
    RAISE EXCEPTION 'SIGNING_SIGNER_COMPANY_MISMATCH: private signer data belongs to its signer''s company'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.signature_xml IS NOT NULL
     AND current_setting('gnubok.recording_signature', true) IS DISTINCT FROM NEW.signer_id::text THEN
    RAISE EXCEPTION 'SIGNING_SIGNATURE_RPC_ONLY: a signature is recorded through record_signing_signature'
      USING ERRCODE = 'restrict_violation';
  END IF;
  RETURN NEW;
END;
$$;
