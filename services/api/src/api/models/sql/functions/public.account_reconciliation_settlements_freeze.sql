CREATE FUNCTION public.account_reconciliation_settlements_freeze() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.company_id IS DISTINCT FROM OLD.company_id
     OR NEW.settlement_id IS DISTINCT FROM OLD.settlement_id
     OR NEW.account_number IS DISTINCT FROM OLD.account_number
     OR NEW.journal_entry_id IS DISTINCT FROM OLD.journal_entry_id
     OR NEW.amount IS DISTINCT FROM OLD.amount
     OR NEW.settled_by IS DISTINCT FROM OLD.settled_by
     OR NEW.settled_at IS DISTINCT FROM OLD.settled_at
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'account_reconciliation_settlements rows are append-only; only the undo stamp may change'
      USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  -- An undone settlement stays undone; the stamp keeps its time. undone_by may
  -- still go to NULL (ON DELETE SET NULL when the person's row is removed).
  IF OLD.undone_at IS NOT NULL AND (
       NEW.undone_at IS DISTINCT FROM OLD.undone_at
       OR (NEW.undone_by IS DISTINCT FROM OLD.undone_by AND NEW.undone_by IS NOT NULL)) THEN
    RAISE EXCEPTION 'an undone settlement cannot be restored or re-stamped; settle the verifikat again instead'
      USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END;
$$;
