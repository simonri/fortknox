CREATE FUNCTION public.shareholder_contributions_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF pg_trigger_depth() > 1 OR current_setting('gnubok.allow_delete', true) = 'true' THEN
    RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
  END IF;
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'CONTRIBUTION_APPEND_ONLY: a shareholder contribution is cancelled, never deleted'
      USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.status = 'booked' AND (
       NEW.company_id IS DISTINCT FROM OLD.company_id
       OR NEW.party_id IS DISTINCT FROM OLD.party_id
       OR NEW.kind IS DISTINCT FROM OLD.kind
       OR NEW.repays_contribution_id IS DISTINCT FROM OLD.repays_contribution_id
       OR NEW.promised_on IS DISTINCT FROM OLD.promised_on
       OR NEW.amount IS DISTINCT FROM OLD.amount
       OR NEW.conditional IS DISTINCT FROM OLD.conditional
       OR NEW.counter_account IS DISTINCT FROM OLD.counter_account
       OR NEW.journal_entry_id IS DISTINCT FROM OLD.journal_entry_id
       OR NEW.status IS DISTINCT FROM OLD.status
       OR NEW.created_by IS DISTINCT FROM OLD.created_by
       OR NEW.created_at IS DISTINCT FROM OLD.created_at) THEN
    RAISE EXCEPTION 'CONTRIBUTION_FROZEN: a booked shareholder contribution keeps its figures; correct the verifikat by storno'
      USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.status = 'cancelled' AND NEW.status IS DISTINCT FROM OLD.status THEN
    RAISE EXCEPTION 'CONTRIBUTION_FROZEN: a cancelled shareholder contribution stays cancelled'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
