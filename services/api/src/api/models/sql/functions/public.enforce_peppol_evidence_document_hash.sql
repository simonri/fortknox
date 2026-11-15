CREATE FUNCTION public.enforce_peppol_evidence_document_hash() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'public', 'extensions'
    AS $$
BEGIN
  IF NEW.document_payload IS NOT NULL
    AND encode(extensions.digest(NEW.document_payload, 'sha256'), 'hex')
      IS DISTINCT FROM NEW.document_sha256
  THEN
    RAISE EXCEPTION 'Peppol evidence document SHA-256 does not match the payload'
      USING ERRCODE = '23514';
  END IF;

  RETURN NEW;
END;
$$;
