CREATE FUNCTION public.guard_transition_split_components() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_row public.asset_components;
  v_split_date date;
BEGIN
  v_row := CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
  IF current_setting('gnubok.allow_delete', true) = 'true'
     OR coalesce(current_setting('gnubok.asset_component_split', true), '') = 'on'
     OR coalesce(current_setting('gnubok.asset_components_backfill', true), '') = 'on' THEN
    RETURN v_row;
  END IF;

  SELECT s.split_date INTO v_split_date
    FROM public.asset_transition_splits s
   WHERE s.asset_id = v_row.asset_id;
  IF NOT FOUND OR OLD.acquisition_date >= v_split_date THEN
    RETURN v_row;
  END IF;

  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'ASSET_CORRECTION_BLOCKED' USING ERRCODE = 'PT409',
      HINT = 'The component was made by the K3 transition split: change or undo the split instead.';
  END IF;

  IF NEW.cost IS DISTINCT FROM OLD.cost
     OR NEW.opening_accumulated_depreciation IS DISTINCT FROM OLD.opening_accumulated_depreciation
     OR NEW.opening_depreciation_date IS DISTINCT FROM OLD.opening_depreciation_date
     OR NEW.acquisition_date IS DISTINCT FROM OLD.acquisition_date
     OR NEW.depreciation_start_date IS DISTINCT FROM OLD.depreciation_start_date THEN
    RAISE EXCEPTION 'ASSET_CORRECTION_BLOCKED' USING ERRCODE = 'PT409',
      HINT = 'The component was made by the K3 transition split: change or undo the split instead.';
  END IF;
  RETURN NEW;
END;
$$;
