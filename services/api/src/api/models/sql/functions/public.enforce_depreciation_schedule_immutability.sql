CREATE FUNCTION public.enforce_depreciation_schedule_immutability() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF OLD.journal_entry_id IS NOT NULL THEN
    -- Storno release: the only change a linked row accepts.
    IF NEW.journal_entry_id IS NULL
       AND NEW.posted_at IS NULL
       AND NEW.planned_depreciation IS NOT DISTINCT FROM OLD.planned_depreciation
       AND NEW.asset_id IS NOT DISTINCT FROM OLD.asset_id
       AND NEW.fiscal_period_id IS NOT DISTINCT FROM OLD.fiscal_period_id
       AND NEW.company_id IS NOT DISTINCT FROM OLD.company_id
       AND EXISTS (
         SELECT 1
         FROM public.journal_entries je
         JOIN public.journal_entries storno
           ON storno.reverses_id = je.id
          AND storno.source_type = 'storno'
          AND storno.status = 'posted'
          AND storno.company_id = OLD.company_id
         WHERE je.id = OLD.journal_entry_id
           AND je.company_id = OLD.company_id
           AND je.status = 'reversed'
       ) THEN
      RETURN NEW;
    END IF;

    IF NEW.planned_depreciation IS DISTINCT FROM OLD.planned_depreciation
       OR NEW.asset_id           IS DISTINCT FROM OLD.asset_id
       OR NEW.fiscal_period_id   IS DISTINCT FROM OLD.fiscal_period_id
       OR NEW.journal_entry_id   IS DISTINCT FROM OLD.journal_entry_id THEN
      RAISE EXCEPTION 'Cannot modify a posted depreciation schedule (id=%)', OLD.id
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END;
$$;
