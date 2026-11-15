CREATE FUNCTION public.invalidate_annual_report_signer_roster_confirmation() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  affected_company_id uuid;
  affected_fiscal_period_id uuid;
  should_invalidate boolean := false;
BEGIN
  IF TG_OP = 'INSERT' THEN
    should_invalidate := NEW.annual_report_version_id IS NULL;
    affected_company_id := NEW.company_id;
    affected_fiscal_period_id := NEW.fiscal_period_id;
  ELSIF TG_OP = 'DELETE' THEN
    should_invalidate := OLD.annual_report_version_id IS NULL;
    affected_company_id := OLD.company_id;
    affected_fiscal_period_id := OLD.fiscal_period_id;
  ELSE
    should_invalidate := OLD.annual_report_version_id IS NULL
      AND NEW.annual_report_version_id IS NULL
      AND (
        NEW.role IS DISTINCT FROM OLD.role
        OR NEW.signer_name IS DISTINCT FROM OLD.signer_name
        OR NEW.status IS DISTINCT FROM OLD.status
      );
    affected_company_id := NEW.company_id;
    affected_fiscal_period_id := NEW.fiscal_period_id;
  END IF;

  IF should_invalidate THEN
    UPDATE public.annual_report_profiles
    SET signer_roster_confirmed_at = NULL
    WHERE company_id = affected_company_id
      AND fiscal_period_id = affected_fiscal_period_id
      AND signer_roster_confirmed_at IS NOT NULL;
  END IF;
  RETURN NULL;
END;
$$;
