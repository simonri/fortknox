CREATE FUNCTION public.enforce_accrual_schedule_delete_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM public.accrual_schedule_installments
     WHERE schedule_id = OLD.id AND journal_entry_id IS NOT NULL
  ) THEN
    RAISE EXCEPTION 'Cannot delete an accrual schedule with posted installments (id=%)', OLD.id
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN OLD;
END;
$$;
