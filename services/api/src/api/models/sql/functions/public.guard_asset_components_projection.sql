CREATE FUNCTION public.guard_asset_components_projection() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
  IF coalesce(current_setting('gnubok.asset_components_sync', true), '') = 'on'
     OR coalesce(current_setting('gnubok.asset_components_backfill', true), '') = 'on' THEN
    RETURN NEW;
  END IF;

  IF TG_OP = 'INSERT' THEN
    IF NEW.k3_components IS NOT NULL THEN
      RAISE EXCEPTION 'assets.k3_components is a projection of asset_components: write the components'
        USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
  END IF;

  IF NEW.k3_components IS DISTINCT FROM OLD.k3_components THEN
    RAISE EXCEPTION 'assets.k3_components is a projection of asset_components: write the components'
      USING ERRCODE = '23514';
  END IF;

  IF (NEW.acquisition_cost IS DISTINCT FROM OLD.acquisition_cost
      OR NEW.salvage_value IS DISTINCT FROM OLD.salvage_value
      OR NEW.opening_accumulated_depreciation IS DISTINCT FROM OLD.opening_accumulated_depreciation
      OR NEW.opening_depreciation_date IS DISTINCT FROM OLD.opening_depreciation_date)
     AND EXISTS (SELECT 1 FROM public.asset_components c WHERE c.asset_id = NEW.id) THEN
    RAISE EXCEPTION 'The cost, salvage value and opening of a component asset are the sum of its components: write the components'
      USING ERRCODE = '23514';
  END IF;

  RETURN NEW;
END;
$$;
