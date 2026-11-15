CREATE FUNCTION public.assign_franvaro_specifikationsnummer_on_update() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
  v_lock_key bigint;
  v_year_month text;
  v_new_num integer;
BEGIN
  IF NEW.franvaro_specifikationsnummer IS NULL
     AND NEW.absence_type IN ('vab', 'parental') THEN
    v_year_month := to_char(NEW.absence_date, 'YYYY-MM');
    v_lock_key := ('x' || substr(replace(NEW.employee_id::text, '-', ''), 1, 8))::bit(32)::bigint
                  # (extract(year FROM NEW.absence_date)::int * 100 + extract(month FROM NEW.absence_date)::int);
    PERFORM pg_advisory_xact_lock(v_lock_key);

    SELECT COALESCE(MAX(franvaro_specifikationsnummer), 0) + 1
      INTO v_new_num
      FROM salary_absence_days
     WHERE employee_id = NEW.employee_id
       AND (extract(year FROM absence_date)::int * 100 + extract(month FROM absence_date)::int)
         = (extract(year FROM NEW.absence_date)::int * 100 + extract(month FROM NEW.absence_date)::int)
       AND franvaro_specifikationsnummer IS NOT NULL;

    NEW.franvaro_specifikationsnummer := v_new_num;

    INSERT INTO public.salary_absence_franvaro_audit (
      absence_day_id, employee_id, absence_date, year_month,
      old_specifikationsnummer, new_specifikationsnummer, trigger_op
    ) VALUES (
      NEW.id, NEW.employee_id, NEW.absence_date, v_year_month,
      OLD.franvaro_specifikationsnummer, v_new_num, 'update'
    );
  END IF;
  RETURN NEW;
END;
$$;
