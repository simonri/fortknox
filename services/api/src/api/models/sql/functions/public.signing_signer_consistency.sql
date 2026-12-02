CREATE FUNCTION public.signing_signer_consistency() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
DECLARE
  v_request public.signing_requests%ROWTYPE;
BEGIN
  -- A signer starts pending; only record_signing_signature makes a signature.
  IF NEW.status <> 'pending' OR NEW.signed_at IS NOT NULL OR NEW.declined_at IS NOT NULL THEN
    RAISE EXCEPTION 'SIGNING_SIGNATURE_RPC_ONLY: a signer is created pending'
      USING ERRCODE = 'check_violation';
  END IF;
  SELECT * INTO v_request FROM public.signing_requests r WHERE r.id = NEW.signing_request_id;
  IF NOT FOUND OR v_request.company_id IS DISTINCT FROM NEW.company_id THEN
    RAISE EXCEPTION 'SIGNING_SIGNER_COMPANY_MISMATCH: a signer belongs to its request''s company'
      USING ERRCODE = 'check_violation';
  END IF;
  IF (v_request.annual_report_version_id IS NULL) <> (NEW.annual_report_signature_id IS NULL) THEN
    RAISE EXCEPTION 'SIGNING_SIGNER_SLOT_MISMATCH: an årsredovisning request has one slot per signer, other requests none'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.annual_report_signature_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM public.arsredovisning_signature_requests s
     WHERE s.id = NEW.annual_report_signature_id
       AND s.company_id = NEW.company_id
       AND s.annual_report_version_id = v_request.annual_report_version_id
  ) THEN
    RAISE EXCEPTION 'SIGNING_SIGNER_SLOT_MISMATCH: the slot is bound to the request''s årsredovisning version'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
