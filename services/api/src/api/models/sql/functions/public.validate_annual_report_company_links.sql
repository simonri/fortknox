CREATE FUNCTION public.validate_annual_report_company_links() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
  linked_version_company uuid;
  linked_version_period uuid;
BEGIN
  IF NOT EXISTS (
    SELECT 1
    FROM public.fiscal_periods fp
    WHERE fp.id = NEW.fiscal_period_id
      AND fp.company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'Fiscal period does not belong to annual report company'
      USING ERRCODE = 'foreign_key_violation';
  END IF;

  IF TG_TABLE_NAME = 'annual_report_validation_runs' THEN
    SELECT company_id, fiscal_period_id
    INTO linked_version_company, linked_version_period
    FROM public.annual_report_versions
    WHERE id = NEW.version_id;
    IF linked_version_company IS DISTINCT FROM NEW.company_id
       OR linked_version_period IS DISTINCT FROM NEW.fiscal_period_id THEN
      RAISE EXCEPTION 'Annual report validation version belongs to another company or period'
        USING ERRCODE = 'foreign_key_violation';
    END IF;
  ELSIF TG_TABLE_NAME = 'annual_report_versions' THEN
    IF NEW.supersedes_version_id IS NOT NULL THEN
      SELECT company_id, fiscal_period_id
      INTO linked_version_company, linked_version_period
      FROM public.annual_report_versions
      WHERE id = NEW.supersedes_version_id;
      IF linked_version_company IS DISTINCT FROM NEW.company_id
         OR linked_version_period IS DISTINCT FROM NEW.fiscal_period_id THEN
        RAISE EXCEPTION 'Superseded annual report version belongs to another company or period'
          USING ERRCODE = 'foreign_key_violation';
      END IF;
    END IF;
  ELSIF TG_TABLE_NAME IN ('arsredovisning_signature_requests', 'arsredovisning_submissions') THEN
    IF NEW.annual_report_version_id IS NOT NULL THEN
      SELECT company_id, fiscal_period_id
      INTO linked_version_company, linked_version_period
      FROM public.annual_report_versions
      WHERE id = NEW.annual_report_version_id;
      IF linked_version_company IS DISTINCT FROM NEW.company_id
         OR linked_version_period IS DISTINCT FROM NEW.fiscal_period_id THEN
        RAISE EXCEPTION 'Linked annual report version belongs to another company or period'
          USING ERRCODE = 'foreign_key_violation';
      END IF;
    END IF;
  END IF;

  RETURN NEW;
END;
$$;
