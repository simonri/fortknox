CREATE FUNCTION public.complete_annual_report_version_signing() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF NEW.status = 'signed'
     AND OLD.status IS DISTINCT FROM 'signed'
     AND NEW.annual_report_version_id IS NOT NULL
     AND NOT EXISTS (
       SELECT 1
       FROM public.arsredovisning_signature_requests pending_signature
       WHERE pending_signature.annual_report_version_id = NEW.annual_report_version_id
         AND pending_signature.status <> 'signed'
     ) THEN
    UPDATE public.annual_report_versions
    SET status = 'signed'
    WHERE id = NEW.annual_report_version_id
      AND company_id = NEW.company_id
      AND fiscal_period_id = NEW.fiscal_period_id
      AND status = 'ready_for_signature';
  END IF;
  RETURN NEW;
END;
$$;
