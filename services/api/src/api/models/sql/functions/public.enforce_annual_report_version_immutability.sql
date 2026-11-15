CREATE FUNCTION public.enforce_annual_report_version_immutability() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF NEW.company_id IS DISTINCT FROM OLD.company_id
     OR NEW.fiscal_period_id IS DISTINCT FROM OLD.fiscal_period_id
     OR NEW.user_id IS DISTINCT FROM OLD.user_id
     OR NEW.version_number IS DISTINCT FROM OLD.version_number
     OR NEW.schema_version IS DISTINCT FROM OLD.schema_version
     OR NEW.framework IS DISTINCT FROM OLD.framework
     OR NEW.report_data IS DISTINCT FROM OLD.report_data
     OR NEW.ixbrl_data IS DISTINCT FROM OLD.ixbrl_data
     OR NEW.content_hash IS DISTINCT FROM OLD.content_hash
     OR NEW.taxonomy_version IS DISTINCT FROM OLD.taxonomy_version
     OR NEW.entry_point IS DISTINCT FROM OLD.entry_point
     OR NEW.validation_summary IS DISTINCT FROM OLD.validation_summary
     OR NEW.supersedes_version_id IS DISTINCT FROM OLD.supersedes_version_id
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'Annual report version content is immutable (id=%)', OLD.id
      USING ERRCODE = 'check_violation';
  END IF;

  IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
    (OLD.status = 'draft' AND NEW.status IN ('ready_for_signature', 'superseded'))
    OR (OLD.status = 'ready_for_signature' AND NEW.status IN ('signed', 'superseded'))
    OR (OLD.status = 'signed' AND NEW.status IN ('filed', 'superseded'))
    OR (OLD.status = 'filed' AND NEW.status IN ('registered', 'superseded'))
  ) THEN
    RAISE EXCEPTION 'Invalid annual report version status transition: % to %', OLD.status, NEW.status
      USING ERRCODE = 'check_violation';
  END IF;

  IF NEW.status = 'signed' AND OLD.status IS DISTINCT FROM 'signed' AND (
    NOT EXISTS (
      SELECT 1
      FROM public.arsredovisning_signature_requests request
      WHERE request.annual_report_version_id = NEW.id
    )
    OR EXISTS (
      SELECT 1
      FROM public.arsredovisning_signature_requests request
      WHERE request.annual_report_version_id = NEW.id
        AND request.status <> 'signed'
    )
  ) THEN
    RAISE EXCEPTION 'Annual report version cannot be signed before every locked signer has signed'
      USING ERRCODE = 'check_violation';
  END IF;

  IF NEW.status = 'filed' AND OLD.status IS DISTINCT FROM 'filed' AND NOT EXISTS (
    SELECT 1
    FROM public.arsredovisning_submissions submission
    WHERE submission.annual_report_version_id = NEW.id
      AND submission.archive_status = 'stored'
      AND submission.uploaded_at IS NOT NULL
      AND submission.idnummer IS NOT NULL
  ) THEN
    RAISE EXCEPTION 'Annual report version cannot be filed without an archived Bolagsverket upload receipt'
      USING ERRCODE = 'check_violation';
  END IF;

  IF NEW.status = 'registered' AND OLD.status IS DISTINCT FROM 'registered' AND NOT EXISTS (
    SELECT 1
    FROM public.arsredovisning_submissions submission
    WHERE submission.annual_report_version_id = NEW.id
      AND submission.status = 'registrerad'
  ) THEN
    RAISE EXCEPTION 'Annual report version cannot be registered without a registered Bolagsverket submission'
      USING ERRCODE = 'check_violation';
  END IF;

  IF OLD.finalized_at IS NOT NULL AND NEW.finalized_at IS DISTINCT FROM OLD.finalized_at THEN
    RAISE EXCEPTION 'Finalization metadata is immutable (id=%)', OLD.id
      USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.finalized_by IS NOT NULL AND NEW.finalized_by IS DISTINCT FROM OLD.finalized_by THEN
    RAISE EXCEPTION 'Finalization metadata is immutable (id=%)', OLD.id
      USING ERRCODE = 'check_violation';
  END IF;

  RETURN NEW;
END;
$$;
