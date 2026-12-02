CREATE FUNCTION public.guard_asset_components_impairment() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF EXISTS (
      SELECT 1
        FROM public.asset_value_adjustments v
        JOIN public.journal_entries je ON je.id = v.journal_entry_id AND je.status = 'posted'
       WHERE v.asset_id = NEW.asset_id
         AND v.component_id IS NULL
    ) THEN
      RAISE EXCEPTION 'ASSET_CORRECTION_BLOCKED' USING ERRCODE = 'PT409',
        HINT = 'The asset has a write-down posted on it as a whole.';
    END IF;
    RETURN NEW;
  END IF;

  IF OLD.derecognised_at IS NULL
     AND NEW.derecognised_at IS NOT NULL
     AND public.asset_net_impairment(OLD.asset_id, OLD.id) <> 0 THEN
    RAISE EXCEPTION 'ASSET_COMPONENT_IMPAIRED' USING ERRCODE = 'PT409';
  END IF;
  RETURN NEW;
END;
$$;
