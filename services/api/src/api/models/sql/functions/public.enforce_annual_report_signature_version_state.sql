CREATE FUNCTION public.enforce_annual_report_signature_version_state() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  linked_version_status text;
  linked_version_finalized_date date;
BEGIN
  IF NEW.status <> 'signed' THEN
    RETURN NEW;
  END IF;
  IF TG_OP = 'UPDATE' AND OLD.status = 'signed' THEN
    RETURN NEW;
  END IF;

  SELECT
    version.status,
    (version.finalized_at AT TIME ZONE 'Europe/Stockholm')::date
  INTO linked_version_status, linked_version_finalized_date
  FROM public.annual_report_versions version
  WHERE version.id = NEW.annual_report_version_id;

  IF linked_version_status IS DISTINCT FROM 'ready_for_signature'
     OR linked_version_finalized_date IS NULL THEN
    RAISE EXCEPTION 'Annual report version is not ready for signature evidence'
      USING ERRCODE = 'check_violation';
  END IF;

  IF (NEW.signed_at AT TIME ZONE 'Europe/Stockholm')::date
       < linked_version_finalized_date
     OR (NEW.signed_at AT TIME ZONE 'Europe/Stockholm')::date
       > (now() AT TIME ZONE 'Europe/Stockholm')::date THEN
    RAISE EXCEPTION 'Signature date must be between version finalization and today'
      USING ERRCODE = 'check_violation';
  END IF;

  RETURN NEW;
END;
$$;
