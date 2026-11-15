CREATE FUNCTION public.enforce_salary_payment_files_worm() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NOT EXISTS (
      SELECT 1 FROM public.salary_runs r
      WHERE r.id = NEW.salary_run_id AND r.company_id = NEW.company_id
    ) THEN
      RAISE EXCEPTION 'salary_payment_files: salary run % does not belong to company %',
        NEW.salary_run_id, NEW.company_id;
    END IF;
    RETURN NEW;
  END IF;

  IF TG_OP = 'DELETE'
     AND current_setting('gnubok.sandbox_cleanup', true) = 'true'
     AND EXISTS (
       SELECT 1 FROM public.company_settings cs
       WHERE cs.company_id = OLD.company_id AND cs.is_sandbox = true
     ) THEN
    RETURN OLD;
  END IF;

  RAISE EXCEPTION 'salary_payment_files are räkenskapsinformation (BFL 7 kap. 1 §) and cannot be modified or deleted';
END;
$$;
