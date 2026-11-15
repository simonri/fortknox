CREATE FUNCTION public.enforce_peppol_delivery_payload_hash() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'public', 'extensions'
    AS $$
BEGIN
  IF encode(extensions.digest(NEW.xml_payload, 'sha256'), 'hex')
    IS DISTINCT FROM NEW.xml_sha256
  THEN
    RAISE EXCEPTION 'Peppol XML SHA-256 does not match the staged payload'
      USING ERRCODE = '23514';
  END IF;

  RETURN NEW;
END;
$$;
