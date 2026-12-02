CREATE FUNCTION public.guard_salary_run_payment_file_version() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.payment_file_version <> 1 THEN
      RAISE EXCEPTION 'salary_runs: a new run starts at payment file version 1';
    END IF;
    RETURN NEW;
  END IF;

  IF NEW.payment_file_version IS DISTINCT FROM OLD.payment_file_version
     AND NOT (
       coalesce(current_setting('gnubok.salary_payment_file_version_raise', true), '') = OLD.id::text
       AND NEW.payment_file_version = OLD.payment_file_version + 1
     ) THEN
    RAISE EXCEPTION 'salary_runs: the payment file version changes only by archiving a confirmed new version of the file';
  END IF;
  RETURN NEW;
END;
$$;
