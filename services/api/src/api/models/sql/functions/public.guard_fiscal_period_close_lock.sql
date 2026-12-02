CREATE FUNCTION public.guard_fiscal_period_close_lock() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
DECLARE
  v_was_closed boolean;
  v_is_closed  boolean;
BEGIN
  -- SECURITY DEFINER functions and foreign key actions run as the owner.
  IF current_user NOT IN ('anon', 'authenticated', 'service_role') THEN
    RETURN NEW;
  END IF;

  IF TG_OP = 'INSERT' THEN
    IF coalesce(NEW.is_closed, false)
       OR NEW.locked_at IS NOT NULL
       OR NEW.closed_at IS NOT NULL
       OR NEW.closing_entry_id IS NOT NULL
       OR coalesce(NEW.closed_externally, false) THEN
      RAISE EXCEPTION 'FISCAL_PERIOD_STATE_GUARDED: a new fiscal period starts open, unlocked and without a closing entry'
        USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
  END IF;

  IF NEW.is_closed IS NOT DISTINCT FROM OLD.is_closed
     AND NEW.locked_at IS NOT DISTINCT FROM OLD.locked_at
     AND NEW.closed_at IS NOT DISTINCT FROM OLD.closed_at
     AND NEW.closing_entry_id IS NOT DISTINCT FROM OLD.closing_entry_id
     AND NEW.closed_externally IS NOT DISTINCT FROM OLD.closed_externally THEN
    RETURN NEW;
  END IF;

  v_was_closed := coalesce(OLD.is_closed, false);
  v_is_closed  := coalesce(NEW.is_closed, false);

  -- An open year that stays open: lock, unlock, link the bokslutsverifikat.
  IF NOT v_was_closed AND NOT v_is_closed THEN
    IF OLD.locked_at IS NOT NULL AND NEW.locked_at IS NOT NULL
       AND NEW.locked_at IS DISTINCT FROM OLD.locked_at THEN
      RAISE EXCEPTION 'FISCAL_PERIOD_STATE_GUARDED: a lock time is set by locking and cleared by unlocking, never rewritten'
        USING ERRCODE = '42501';
    END IF;
    -- An open year may drop a stale closed_at, never gain one.
    IF NEW.closed_at IS NOT NULL AND NEW.closed_at IS DISTINCT FROM OLD.closed_at THEN
      RAISE EXCEPTION 'FISCAL_PERIOD_STATE_GUARDED: closed_at is set only by closing the fiscal period'
        USING ERRCODE = '42501';
    END IF;
    IF NEW.closed_externally IS DISTINCT FROM OLD.closed_externally THEN
      RAISE EXCEPTION 'FISCAL_PERIOD_STATE_GUARDED: closed_externally changes only with klarmarkera and its undo'
        USING ERRCODE = '42501';
    END IF;
    IF NEW.closing_entry_id IS NOT NULL
       AND NEW.closing_entry_id IS DISTINCT FROM OLD.closing_entry_id
       AND NOT EXISTS (
         SELECT 1 FROM public.journal_entries je
          WHERE je.id = NEW.closing_entry_id
            AND je.company_id = NEW.company_id
            AND je.fiscal_period_id = NEW.id
            AND je.source_type = 'year_end'
            AND je.status = 'posted'
       ) THEN
      RAISE EXCEPTION 'FISCAL_PERIOD_STATE_GUARDED: closing_entry_id must be the posted year_end entry of this fiscal period'
        USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
  END IF;

  -- Closing: with the bokslut booked here, or klarmarkera for a year closed
  -- in the previous system. Either way locked and with its close time.
  IF NOT v_was_closed AND v_is_closed THEN
    IF NEW.locked_at IS NULL OR NEW.closed_at IS NULL THEN
      RAISE EXCEPTION 'FISCAL_PERIOD_STATE_GUARDED: a fiscal period is closed locked and with closed_at set'
        USING ERRCODE = '42501';
    END IF;
    IF NEW.closing_entry_id IS NOT NULL THEN
      IF NEW.closed_externally IS DISTINCT FROM OLD.closed_externally THEN
        RAISE EXCEPTION 'FISCAL_PERIOD_STATE_GUARDED: a year with its closing entry here is closed with it, not marked closed in the previous system'
          USING ERRCODE = '42501';
      END IF;
      IF NOT EXISTS (
           SELECT 1 FROM public.journal_entries je
            WHERE je.id = NEW.closing_entry_id
              AND je.company_id = NEW.company_id
              AND je.fiscal_period_id = NEW.id
              AND je.source_type = 'year_end'
              AND je.status = 'posted'
         ) THEN
        RAISE EXCEPTION 'FISCAL_PERIOD_STATE_GUARDED: a year closed with a bokslut needs its posted year_end entry'
          USING ERRCODE = '42501';
      END IF;
    ELSIF NOT coalesce(NEW.closed_externally, false)
          OR NOT (NEW.period_end < public.stockholm_today()) THEN
      RAISE EXCEPTION 'FISCAL_PERIOD_STATE_GUARDED: without a bokslut here, only a year that has ended can be marked closed in the previous system'
        USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
  END IF;

  -- Reopening.
  IF v_was_closed AND NOT v_is_closed THEN
    -- Undo klarmarkera: the close was a person's decision, not a bokslut here.
    IF coalesce(OLD.closed_externally, false)
       AND OLD.closing_entry_id IS NULL
       AND NEW.closing_entry_id IS NULL
       AND NOT coalesce(NEW.closed_externally, false)
       AND NEW.closed_at IS NULL
       AND NEW.locked_at IS NULL THEN
      RETURN NEW;
    END IF;
    -- Support's administrative undo of a bokslut
    -- (scripts/undo-year-end-closing.ts, service role only): opens and
    -- unlocks the year and keeps the closing entry attached until its storno
    -- is posted.
    IF current_user = 'service_role'
       AND OLD.closing_entry_id IS NOT NULL
       AND NEW.closing_entry_id IS NOT DISTINCT FROM OLD.closing_entry_id
       AND NEW.closed_externally IS NOT DISTINCT FROM OLD.closed_externally
       AND NEW.closed_at IS NULL
       AND NEW.locked_at IS NULL THEN
      RETURN NEW;
    END IF;
    RAISE EXCEPTION 'FISCAL_PERIOD_STATE_GUARDED: a year closed with a bokslut is reopened through reopen_closed_fiscal_year'
      USING ERRCODE = '42501';
  END IF;

  -- A closed year that stays closed keeps its close, lock and closing entry.
  RAISE EXCEPTION 'FISCAL_PERIOD_STATE_GUARDED: a closed fiscal period keeps its close, lock and closing entry'
    USING ERRCODE = '42501';
END;
$$;
