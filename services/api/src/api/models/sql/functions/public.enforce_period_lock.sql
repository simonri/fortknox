CREATE FUNCTION public.enforce_period_lock() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_is_closed boolean;
  v_locked_at timestamptz;
  v_period_name text;
BEGIN
  SELECT is_closed, locked_at, name
  INTO v_is_closed, v_locked_at, v_period_name
  FROM public.fiscal_periods
  WHERE id = NEW.fiscal_period_id;

  IF v_is_closed OR v_locked_at IS NOT NULL THEN
    -- Renumbering by support_remove_undone_sie_import (crm#1954) in a
    -- locked, not closed, year: a posted verifikat of the one replacement
    -- import it names, voucher_number (and updated_at) only, while
    -- api.bookkeeping.support_sie_removal holds the flag (sanctioned()).
    IF TG_OP = 'UPDATE' AND NOT coalesce(v_is_closed, false)
       AND coalesce(current_setting('gnubok.support_sie_renumber', true), '') <> '' THEN
      IF OLD.status = 'posted' AND NEW.status = 'posted'
         AND current_setting('gnubok.support_sie_renumber', true) = OLD.import_batch_id::text
         AND (to_jsonb(NEW) - 'voucher_number' - 'updated_at')
           = (to_jsonb(OLD) - 'voucher_number' - 'updated_at') THEN
        RETURN NEW;
      END IF;
    END IF;
    RAISE EXCEPTION 'Cannot write to locked/closed fiscal period "%" (is_closed=%, locked_at=%)',
      v_period_name, v_is_closed, v_locked_at;
  END IF;

  RETURN NEW;
END;
$$;
