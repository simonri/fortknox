CREATE FUNCTION public.sync_asset_components_projection() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_asset_id uuid;
  v_count integer;
  v_json jsonb;
  v_cost numeric;
  v_opening numeric;
  v_opening_date date;
BEGIN
  IF coalesce(current_setting('gnubok.asset_components_backfill', true), '') = 'on' THEN
    RETURN NULL;
  END IF;

  v_asset_id := CASE WHEN TG_OP = 'DELETE' THEN OLD.asset_id ELSE NEW.asset_id END;

  SELECT count(*),
         jsonb_agg(
           jsonb_build_object(
             'component_id', c.id,
             'name', c.name,
             'cost', c.cost,
             'useful_life_months', c.useful_life_months,
             'salvage_value', c.salvage_value
           ) ORDER BY c.sort_order, c.created_at, c.id
         ),
         coalesce(sum(c.cost), 0),
         coalesce(sum(c.opening_accumulated_depreciation), 0),
         max(c.opening_depreciation_date)
    INTO v_count, v_json, v_cost, v_opening, v_opening_date
    FROM public.asset_components c
   WHERE c.asset_id = v_asset_id
     AND c.derecognised_at IS NULL;

  PERFORM set_config('gnubok.asset_components_sync', 'on', true);
  IF v_count = 0 THEN
    -- The breakdown was cleared before anything was posted: a plain asset
    -- again, with the cost and opening it last had.
    UPDATE public.assets a
       SET k3_components = NULL
     WHERE a.id = v_asset_id
       AND a.k3_components IS NOT NULL;
  ELSE
    UPDATE public.assets a
       SET k3_components = v_json,
           acquisition_cost = v_cost,
           salvage_value = 0,
           opening_accumulated_depreciation = v_opening,
           opening_depreciation_date = CASE WHEN v_opening > 0 THEN v_opening_date END
     WHERE a.id = v_asset_id
       AND a.disposed_at IS NULL
       AND (a.k3_components IS DISTINCT FROM v_json
            OR a.acquisition_cost IS DISTINCT FROM v_cost
            OR a.salvage_value <> 0
            OR a.opening_accumulated_depreciation IS DISTINCT FROM v_opening
            OR a.opening_depreciation_date IS DISTINCT FROM CASE WHEN v_opening > 0 THEN v_opening_date END);
  END IF;
  PERFORM set_config('gnubok.asset_components_sync', 'off', true);
  RETURN NULL;
END;
$$;
