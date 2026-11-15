CREATE FUNCTION public.enforce_opening_balances_lock() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF EXISTS (
    SELECT 1
    FROM public.salary_run_employees sre
    JOIN public.salary_runs sr ON sr.id = sre.salary_run_id
    WHERE sre.employee_id = NEW.employee_id
      AND sre.company_id = NEW.company_id
      AND sr.status = 'booked'
  ) THEN
    RAISE EXCEPTION
      'Ingående saldon är låsta: den anställda har en bokförd lönekörning.'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
