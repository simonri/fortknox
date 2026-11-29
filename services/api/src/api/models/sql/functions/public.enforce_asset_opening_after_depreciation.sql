CREATE FUNCTION public.enforce_asset_opening_after_depreciation() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
  IF coalesce(current_setting('gnubok.asset_components_sync', true), '') = 'on' THEN
    RETURN NEW;
  END IF;
  IF EXISTS (
    SELECT 1 FROM public.depreciation_schedules ds
    WHERE ds.asset_id = OLD.id AND ds.company_id = OLD.company_id
      AND ds.journal_entry_id IS NOT NULL
  ) OR EXISTS (
    SELECT 1
      FROM public.asset_value_adjustments v
      JOIN public.journal_entries je ON je.id = v.journal_entry_id AND je.status = 'posted'
     WHERE v.asset_id = OLD.id AND v.company_id = OLD.company_id
  ) THEN
    RAISE EXCEPTION 'ASSET_CORRECTION_BLOCKED' USING ERRCODE = 'PT409';
  END IF;
  RETURN NEW;
END;
$$;
