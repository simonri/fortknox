CREATE FUNCTION public.dividends_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF pg_trigger_depth() > 1 OR current_setting('gnubok.allow_delete', true) = 'true' THEN
    RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
  END IF;
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'DIVIDEND_APPEND_ONLY: a dividend is cancelled, never deleted'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.company_id IS DISTINCT FROM OLD.company_id
     OR NEW.created_by IS DISTINCT FROM OLD.created_by
     OR NEW.created_at IS DISTINCT FROM OLD.created_at
     OR NEW.origin IS DISTINCT FROM OLD.origin THEN
    RAISE EXCEPTION 'DIVIDEND_APPEND_ONLY: who and where a dividend came from never change'
      USING ERRCODE = 'check_violation';
  END IF;
  -- A booking claims its step first (decided -> booked, booked -> paid) and
  -- writes the verifikat id after the engine posted it, so two approvals
  -- racing each other cannot both post. A claim whose posting failed (no
  -- verifikat id yet) is released back one step; nothing else goes back.
  IF OLD.status = 'paid' AND NEW.status IS DISTINCT FROM OLD.status
     AND NOT (NEW.status = 'booked' AND OLD.payout_entry_id IS NULL AND OLD.origin = 'register') THEN
    RAISE EXCEPTION 'DIVIDEND_STATUS_INVALID: a paid dividend does not change status'
      USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.status = 'cancelled' AND NEW.status IS DISTINCT FROM OLD.status THEN
    RAISE EXCEPTION 'DIVIDEND_STATUS_INVALID: a cancelled dividend does not change status'
      USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.status = 'booked' AND NEW.status NOT IN ('booked', 'paid')
     AND NOT (NEW.status = 'decided' AND OLD.decision_entry_id IS NULL AND OLD.origin = 'register') THEN
    RAISE EXCEPTION 'DIVIDEND_STATUS_INVALID: a booked dividend can only be paid'
      USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.status <> 'decided' AND NEW.status <> 'decided' THEN
    IF NEW.decided_on IS DISTINCT FROM OLD.decided_on
       OR NEW.decided_by IS DISTINCT FROM OLD.decided_by
       OR NEW.share_class_ids IS DISTINCT FROM OLD.share_class_ids
       OR NEW.amount_per_share IS DISTINCT FROM OLD.amount_per_share
       OR NEW.total_amount IS DISTINCT FROM OLD.total_amount
       OR NEW.record_date IS DISTINCT FROM OLD.record_date
       OR NEW.record_date_basis IS DISTINCT FROM OLD.record_date_basis
       OR NEW.payment_date IS DISTINCT FROM OLD.payment_date
       OR NEW.source_account IS DISTINCT FROM OLD.source_account
       OR NEW.prudence_confirmed IS DISTINCT FROM OLD.prudence_confirmed
       OR NEW.equity_check IS DISTINCT FROM OLD.equity_check
       OR (OLD.decision_entry_id IS NOT NULL AND NEW.decision_entry_id IS DISTINCT FROM OLD.decision_entry_id)
       OR (OLD.decision_id IS NOT NULL AND NEW.decision_id IS DISTINCT FROM OLD.decision_id)
       OR (OLD.payout_entry_id IS NOT NULL AND NEW.payout_entry_id IS DISTINCT FROM OLD.payout_entry_id)
       OR (OLD.payout_entry_id IS NOT NULL AND NEW.paid_on IS DISTINCT FROM OLD.paid_on) THEN
      RAISE EXCEPTION 'DIVIDEND_FROZEN: a booked dividend keeps its decision; correct the verifikat by storno'
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END;
$$;
