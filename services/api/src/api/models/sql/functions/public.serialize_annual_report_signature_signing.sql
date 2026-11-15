CREATE FUNCTION public.serialize_annual_report_signature_signing() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF NEW.status = 'signed'
     AND OLD.status IS DISTINCT FROM 'signed'
     AND NEW.annual_report_version_id IS NOT NULL THEN
    PERFORM pg_advisory_xact_lock(
      hashtextextended(NEW.annual_report_version_id::text, 0)
    );
  END IF;
  RETURN NEW;
END;
$$;
