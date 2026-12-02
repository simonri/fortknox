CREATE FUNCTION public.guard_asset_components() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_row public.asset_components;
  v_asset_company uuid;
  v_asset_disposed date;
  v_asset_acquired date;
  v_asset_has_components boolean;
  v_asset_plain_history boolean;
  v_posted boolean;
BEGIN
  IF TG_OP = 'DELETE' THEN
    v_row := OLD;
    -- Tenant teardown removes the register with the verifikat.
    IF current_setting('gnubok.allow_delete', true) = 'true' THEN
      RETURN OLD;
    END IF;
  ELSE
    v_row := NEW;
  END IF;

  IF coalesce(current_setting('gnubok.asset_components_backfill', true), '') = 'on' THEN
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
  END IF;

  -- The asset row lock is what component edits and the posting RPCs
  -- (commit_asset_depreciation, commit_asset_disposal,
  -- commit_asset_component_replacement) serialise on: a proposal computed
  -- before an edit is refused by its snapshot check, never posted stale.
  SELECT a.company_id, a.disposed_at, a.acquisition_date
    INTO v_asset_company, v_asset_disposed, v_asset_acquired
    FROM public.assets a
   WHERE a.id = v_row.asset_id
   FOR UPDATE;

  IF NOT FOUND THEN
    -- The asset is being deleted and its components go with it (ON DELETE
    -- CASCADE): delete_never_posted_asset decided that under the lock.
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'Asset not found: %', v_row.asset_id USING ERRCODE = '23503';
  END IF;

  IF TG_OP = 'INSERT' THEN
    IF NEW.company_id IS DISTINCT FROM v_asset_company THEN
      RAISE EXCEPTION 'Component company does not match its asset' USING ERRCODE = '23514';
    END IF;
    IF v_asset_disposed IS NOT NULL THEN
      RAISE EXCEPTION 'Cannot add a component to a disposed asset (id=%)', NEW.asset_id
        USING ERRCODE = '23514';
    END IF;
    IF NEW.acquisition_date < v_asset_acquired THEN
      RAISE EXCEPTION 'A component cannot be acquired before its asset' USING ERRCODE = '23514';
    END IF;
    IF NEW.derecognised_at IS NOT NULL THEN
      RAISE EXCEPTION 'A component is derecognised only by commit_asset_component_replacement'
        USING ERRCODE = '23514';
    END IF;

    SELECT EXISTS (SELECT 1 FROM public.asset_components c WHERE c.asset_id = NEW.asset_id)
      INTO v_asset_has_components;
    -- Depreciation posted on the asset as a whole (no component split): its
    -- plan cannot be continued per component by adding rows. A K3 split of
    -- an asset with history sets each component's opening from the carrying
    -- amount at the split date (K3 35.18) and goes through its own RPC.
    SELECT EXISTS (
      SELECT 1 FROM public.depreciation_schedules ds
       WHERE ds.asset_id = NEW.asset_id
         AND ds.journal_entry_id IS NOT NULL
         AND NOT EXISTS (
           SELECT 1 FROM public.depreciation_schedule_components dsc WHERE dsc.schedule_id = ds.id
         )
    ) INTO v_asset_plain_history;
    IF NOT v_asset_has_components AND v_asset_plain_history
       AND coalesce(current_setting('gnubok.asset_component_split', true), '') <> 'on' THEN
      RAISE EXCEPTION 'ASSET_CORRECTION_BLOCKED' USING ERRCODE = 'PT409',
        HINT = 'Depreciation is posted on the asset as a whole; split it into components with the K3 split instead.';
    END IF;
    -- An opening balance describes depreciation before the asset's history
    -- in Accounted. Once the asset has posted history, a new (tillkommande)
    -- component starts at zero.
    IF NEW.opening_accumulated_depreciation > 0
       AND coalesce(current_setting('gnubok.asset_component_split', true), '') <> 'on'
       AND EXISTS (
         SELECT 1 FROM public.depreciation_schedules ds
          WHERE ds.asset_id = NEW.asset_id AND ds.journal_entry_id IS NOT NULL
       ) THEN
      RAISE EXCEPTION 'ASSET_CORRECTION_BLOCKED' USING ERRCODE = 'PT409';
    END IF;
    RETURN NEW;
  END IF;

  v_posted := public.asset_component_has_posted_depreciation(v_row.id);

  IF TG_OP = 'DELETE' THEN
    IF v_asset_disposed IS NOT NULL THEN
      RAISE EXCEPTION 'Cannot delete a component of a disposed asset (id=%)', OLD.asset_id
        USING ERRCODE = '23514';
    END IF;
    IF OLD.derecognised_at IS NOT NULL OR v_posted THEN
      RAISE EXCEPTION 'Cannot delete a component that has reached the books (id=%)', OLD.id
        USING ERRCODE = '23514',
              HINT = 'Replace or derecognise the component instead. The register row is räkenskapsinformation (BFL 7 kap.).';
    END IF;
    RETURN OLD;
  END IF;

  -- UPDATE
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.asset_id IS DISTINCT FROM OLD.asset_id
     OR NEW.company_id IS DISTINCT FROM OLD.company_id
     OR NEW.user_id IS DISTINCT FROM OLD.user_id
     OR NEW.replaces_component_id IS DISTINCT FROM OLD.replaces_component_id THEN
    RAISE EXCEPTION 'A component''s identity and trail are immutable' USING ERRCODE = '23514';
  END IF;

  IF v_asset_disposed IS NOT NULL THEN
    RAISE EXCEPTION 'Cannot modify a component of a disposed asset (id=%)', OLD.asset_id
      USING ERRCODE = '23514';
  END IF;

  IF NEW.derecognised_at IS DISTINCT FROM OLD.derecognised_at
     OR NEW.derecognition_journal_entry_id IS DISTINCT FROM OLD.derecognition_journal_entry_id
     OR NEW.derecognition_depreciation IS DISTINCT FROM OLD.derecognition_depreciation THEN
    IF OLD.derecognised_at IS NULL
       AND coalesce(current_setting('gnubok.asset_component_derecognition', true), '') = 'on' THEN
      NULL; -- commit_asset_component_replacement, in its voucher transaction
    ELSIF OLD.derecognised_at IS NOT NULL
       AND NEW.derecognised_at IS NULL
       AND NEW.derecognition_journal_entry_id IS NULL
       AND NEW.derecognition_depreciation = 0
       -- Storno release, the trust rule of 20260925194235: the reversed flag
       -- alone is not trusted, the posted storno that reverses the voucher
       -- must exist.
       AND EXISTS (
         SELECT 1
           FROM public.journal_entries je
           JOIN public.journal_entries storno
             ON storno.reverses_id = je.id
            AND storno.source_type = 'storno'
            AND storno.status = 'posted'
            AND storno.company_id = OLD.company_id
          WHERE je.id = OLD.derecognition_journal_entry_id
            AND je.company_id = OLD.company_id
            AND je.status = 'reversed'
       ) THEN
      NULL;
    ELSE
      RAISE EXCEPTION 'A component is derecognised only by commit_asset_component_replacement and released only by the storno of that voucher'
        USING ERRCODE = '23514';
    END IF;
    -- Nothing else changes in the same statement.
    IF NEW.name IS DISTINCT FROM OLD.name
       OR NEW.cost IS DISTINCT FROM OLD.cost
       OR NEW.useful_life_months IS DISTINCT FROM OLD.useful_life_months
       OR NEW.salvage_value IS DISTINCT FROM OLD.salvage_value
       OR NEW.acquisition_date IS DISTINCT FROM OLD.acquisition_date
       OR NEW.depreciation_start_date IS DISTINCT FROM OLD.depreciation_start_date
       OR NEW.opening_accumulated_depreciation IS DISTINCT FROM OLD.opening_accumulated_depreciation
       OR NEW.opening_depreciation_date IS DISTINCT FROM OLD.opening_depreciation_date
       OR NEW.sort_order IS DISTINCT FROM OLD.sort_order THEN
      RAISE EXCEPTION 'A derecognition changes only the derecognition columns' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
  END IF;

  IF OLD.derecognised_at IS NOT NULL THEN
    RAISE EXCEPTION 'Cannot modify a derecognised component (id=%)', OLD.id USING ERRCODE = '23514';
  END IF;

  -- Once the component's plan has driven a posting, its basis (cost, dates,
  -- opening) is locked: a correction goes through storno. Useful life,
  -- salvage value and name stay editable: a changed estimate is applied
  -- prospectively (K3 10.9-10.10), which the engine does from the posted
  -- history.
  IF v_posted THEN
    IF NEW.opening_accumulated_depreciation IS DISTINCT FROM OLD.opening_accumulated_depreciation
       OR NEW.opening_depreciation_date IS DISTINCT FROM OLD.opening_depreciation_date
       OR NEW.cost IS DISTINCT FROM OLD.cost
       OR NEW.acquisition_date IS DISTINCT FROM OLD.acquisition_date
       OR NEW.depreciation_start_date IS DISTINCT FROM OLD.depreciation_start_date THEN
      RAISE EXCEPTION 'ASSET_CORRECTION_BLOCKED' USING ERRCODE = 'PT409';
    END IF;
  END IF;

  IF NEW.acquisition_date < v_asset_acquired THEN
    RAISE EXCEPTION 'A component cannot be acquired before its asset' USING ERRCODE = '23514';
  END IF;

  RETURN NEW;
END;
$$;
