CREATE FUNCTION public.set_asset_tax_plan_applies_from() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_lock date;
  v_from date;
BEGIN
  -- Not a change of the plan: the date stays what it was (a caller cannot
  -- move it on its own).
  IF TG_OP = 'UPDATE' THEN
    IF OLD.tax_depreciation_rate IS NOT DISTINCT FROM NEW.tax_depreciation_rate
       AND OLD.tax_depreciation_from IS NOT DISTINCT FROM NEW.tax_depreciation_from
       AND OLD.tax_primary_allowance IS NOT DISTINCT FROM NEW.tax_primary_allowance THEN
      NEW.tax_plan_applies_from := OLD.tax_plan_applies_from;
      RETURN NEW;
    END IF;
  END IF;

  SELECT cs.bookkeeping_locked_through INTO v_lock
    FROM public.company_settings cs
   WHERE cs.company_id = NEW.company_id;

  -- The day after the last fiscal year whose declaration may not move.
  SELECT max(fp.period_end) + 1 INTO v_from
    FROM public.fiscal_periods fp
   WHERE fp.company_id = NEW.company_id
     AND (fp.is_closed
          OR fp.locked_at IS NOT NULL
          OR fp.closing_entry_id IS NOT NULL
          OR (v_lock IS NOT NULL AND fp.period_end <= v_lock));

  IF TG_OP = 'UPDATE' THEN
    IF OLD.tax_plan_applies_from IS NOT NULL AND v_from IS NOT NULL AND OLD.tax_plan_applies_from < v_from THEN
      RAISE EXCEPTION 'TAX_PLAN_USED_BY_CLOSED_YEAR' USING ERRCODE = 'PT409',
        HINT = 'The tax plan was applied to a fiscal year that is now closed or locked; that year''s INK2 may not move.';
    END IF;
  END IF;

  IF NEW.tax_depreciation_rate IS NULL THEN
    NEW.tax_plan_applies_from := NULL;
  ELSE
    -- No year closed yet: every year of the company, the one the asset was
    -- acquired in included.
    NEW.tax_plan_applies_from := coalesce(
      v_from,
      LEAST(
        (SELECT min(fp.period_start) FROM public.fiscal_periods fp WHERE fp.company_id = NEW.company_id),
        NEW.acquisition_date
      )
    );
  END IF;
  RETURN NEW;
END;
$$;
