CREATE FUNCTION public.freeze_salary_payment_order() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.salary_run_id IS DISTINCT FROM OLD.salary_run_id
     OR NEW.employee_id IS DISTINCT FROM OLD.employee_id THEN
    RAISE EXCEPTION 'payment_orders: the salary run and employee of an order never change'
      USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.purpose = 'salary' AND (
       NEW.amount IS DISTINCT FROM OLD.amount
       OR NEW.currency IS DISTINCT FROM OLD.currency
       OR NEW.payee_type IS DISTINCT FROM OLD.payee_type
       OR NEW.payee_clearing IS DISTINCT FROM OLD.payee_clearing
       OR NEW.payee_account IS DISTINCT FROM OLD.payee_account
       OR NEW.payee_name IS DISTINCT FROM OLD.payee_name
       OR NEW.payee_source IS DISTINCT FROM OLD.payee_source
       OR NEW.reference_type IS DISTINCT FROM OLD.reference_type
       OR NEW.reference IS DISTINCT FROM OLD.reference) THEN
    RAISE EXCEPTION 'payment_orders: a salary payment pays what the run computed; prepare a new one instead of editing it'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
