CREATE FUNCTION public.enforce_supplier_payment_batch_immutability() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.company_id IS DISTINCT FROM OLD.company_id
     OR NEW.user_id IS DISTINCT FROM OLD.user_id
     OR NEW.format IS DISTINCT FROM OLD.format
     OR NEW.currency IS DISTINCT FROM OLD.currency
     OR NEW.total_amount IS DISTINCT FROM OLD.total_amount
     OR NEW.item_count IS DISTINCT FROM OLD.item_count
     OR NEW.msg_id IS DISTINCT FROM OLD.msg_id
     OR NEW.debtor_snapshot IS DISTINCT FROM OLD.debtor_snapshot
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'supplier_payment_batches are immutable snapshots: only lifecycle and download metadata may change';
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status
     AND NOT (OLD.status = 'created' AND NEW.status = 'cancelled') THEN
    RAISE EXCEPTION 'supplier_payment_batches: the only status transition is created -> cancelled';
  END IF;
  -- Cancellation metadata is audit data: it may only be written as part of
  -- the created -> cancelled transition. Exception: cancelled_by may become
  -- NULL at any time, because the FK's ON DELETE SET NULL fires this same
  -- trigger when the cancelling user's account is deleted.
  IF NOT (OLD.status = 'created' AND NEW.status = 'cancelled') THEN
    IF NEW.cancelled_at IS DISTINCT FROM OLD.cancelled_at THEN
      RAISE EXCEPTION 'supplier_payment_batches: cancelled_at may only be set by the created -> cancelled transition';
    END IF;
    IF NEW.cancelled_by IS DISTINCT FROM OLD.cancelled_by AND NEW.cancelled_by IS NOT NULL THEN
      RAISE EXCEPTION 'supplier_payment_batches: cancelled_by may only be set by the created -> cancelled transition';
    END IF;
  END IF;
  RETURN NEW;
END;
$$;
