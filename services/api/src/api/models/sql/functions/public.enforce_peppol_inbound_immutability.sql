CREATE FUNCTION public.enforce_peppol_inbound_immutability() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'public'
    AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'Inbound Peppol documents cannot be deleted (BFL 7 kap)'
      USING ERRCODE = '42501';
  END IF;

  IF OLD.xml_payload IS NOT NULL AND NEW.xml_payload IS DISTINCT FROM OLD.xml_payload THEN
    RAISE EXCEPTION 'Inbound Peppol document payload is immutable' USING ERRCODE = '42501';
  END IF;
  IF OLD.xml_sha256 IS NOT NULL AND NEW.xml_sha256 IS DISTINCT FROM OLD.xml_sha256 THEN
    RAISE EXCEPTION 'Inbound Peppol document hash is immutable' USING ERRCODE = '42501';
  END IF;
  IF NEW.provider IS DISTINCT FROM OLD.provider
    OR NEW.provider_document_id IS DISTINCT FROM OLD.provider_document_id
    OR NEW.document_type IS DISTINCT FROM OLD.document_type
    OR NEW.received_at IS DISTINCT FROM OLD.received_at
  THEN
    RAISE EXCEPTION 'Inbound Peppol document identity is immutable' USING ERRCODE = '42501';
  END IF;
  IF OLD.company_id IS NOT NULL AND NEW.company_id IS DISTINCT FROM OLD.company_id THEN
    RAISE EXCEPTION 'Inbound Peppol document cannot be re-routed once routed' USING ERRCODE = '42501';
  END IF;

  RETURN NEW;
END;
$$;
