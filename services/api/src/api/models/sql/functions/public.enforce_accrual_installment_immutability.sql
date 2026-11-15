CREATE FUNCTION public.enforce_accrual_installment_immutability() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF OLD.journal_entry_id IS NOT NULL THEN
    IF NEW.amount            IS DISTINCT FROM OLD.amount
       OR NEW.period_month   IS DISTINCT FROM OLD.period_month
       OR NEW.schedule_id    IS DISTINCT FROM OLD.schedule_id
       OR NEW.journal_entry_id IS DISTINCT FROM OLD.journal_entry_id THEN
      RAISE EXCEPTION 'Cannot modify a posted accrual installment (id=%)', OLD.id
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END;
$$;
