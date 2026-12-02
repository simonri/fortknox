CREATE FUNCTION public.enforce_salary_payment_file_version() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_current integer;
BEGIN
  IF NEW.format <> 'pain001' THEN
    IF NEW.version <> 1 OR NEW.previous_not_approved_confirmed THEN
      RAISE EXCEPTION 'salary_payment_files: only a pain.001 payment file has versions';
    END IF;
    RETURN NEW;
  END IF;

  SELECT r.payment_file_version INTO v_current
  FROM public.salary_runs r
  WHERE r.id = NEW.salary_run_id AND r.company_id = NEW.company_id
  FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'salary_payment_files: salary run % does not belong to company %',
      NEW.salary_run_id, NEW.company_id;
  END IF;

  IF NEW.version = v_current THEN
    RETURN NEW;
  END IF;

  IF NEW.version = v_current + 1 THEN
    IF NOT NEW.previous_not_approved_confirmed THEN
      RAISE EXCEPTION 'salary_payment_files: a new payment file version needs the confirmation that the earlier file was not approved at the bank';
    END IF;
    PERFORM set_config('gnubok.salary_payment_file_version_raise', NEW.salary_run_id::text, true);
    UPDATE public.salary_runs SET payment_file_version = NEW.version WHERE id = NEW.salary_run_id;
    PERFORM set_config('gnubok.salary_payment_file_version_raise', '', true);
    RETURN NEW;
  END IF;

  RAISE EXCEPTION 'salary_payment_files: version % is neither the run''s current payment file version % nor the next one',
    NEW.version, v_current;
END;
$$;
