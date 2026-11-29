CREATE FUNCTION public.capital_changes_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF pg_trigger_depth() > 1 OR current_setting('gnubok.allow_delete', true) = 'true' THEN
    RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
  END IF;
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'CAPITAL_CHANGE_APPEND_ONLY: a capital change is cancelled, never deleted'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.company_id IS DISTINCT FROM OLD.company_id
     OR NEW.kind IS DISTINCT FROM OLD.kind
     OR NEW.created_by IS DISTINCT FROM OLD.created_by
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'CAPITAL_CHANGE_APPEND_ONLY: what a capital change is never changes'
      USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.status IN ('registered', 'cancelled') AND NEW.status IS DISTINCT FROM OLD.status THEN
    RAISE EXCEPTION 'CAPITAL_CHANGE_FROZEN: a % capital change keeps its status', OLD.status
      USING ERRCODE = 'check_violation';
  END IF;
  -- Once money was booked or the change registered, the figures stay.
  IF (OLD.payment_entry_id IS NOT NULL OR OLD.status = 'registered') AND (
       NEW.decided_on IS DISTINCT FROM OLD.decided_on
       OR NEW.share_count IS DISTINCT FROM OLD.share_count
       OR NEW.share_capital_amount IS DISTINCT FROM OLD.share_capital_amount
       OR NEW.price_per_share IS DISTINCT FROM OLD.price_per_share
       OR NEW.premium_amount IS DISTINCT FROM OLD.premium_amount
       OR NEW.source_account IS DISTINCT FROM OLD.source_account
       OR NEW.purpose IS DISTINCT FROM OLD.purpose
       OR NEW.target_account IS DISTINCT FROM OLD.target_account
       OR (OLD.payment_entry_id IS NOT NULL AND NEW.payment_entry_id IS DISTINCT FROM OLD.payment_entry_id)
       OR (OLD.registration_entry_id IS NOT NULL AND NEW.registration_entry_id IS DISTINCT FROM OLD.registration_entry_id)
       OR (OLD.registered_on IS NOT NULL AND NEW.registered_on IS DISTINCT FROM OLD.registered_on)) THEN
    RAISE EXCEPTION 'CAPITAL_CHANGE_FROZEN: a booked capital change keeps its figures; correct the verifikat by storno'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
