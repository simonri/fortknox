CREATE FUNCTION public.check_salary_day_hours_cap() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
  v_employee_id  UUID;
  v_date         DATE;
  v_other_total  NUMERIC(6, 2);
  v_same_total   NUMERIC(6, 2);
  v_total        NUMERIC(6, 2);
BEGIN
  -- Resolve the (employee, date) pair from whichever table fired the trigger.
  IF TG_TABLE_NAME = 'salary_worked_days' THEN
    v_employee_id := NEW.employee_id;
    v_date        := NEW.work_date;

    SELECT COALESCE(SUM(hours), 0) INTO v_other_total
      FROM public.salary_absence_days
     WHERE employee_id = v_employee_id
       AND absence_date = v_date;

    SELECT COALESCE(SUM(hours), 0) INTO v_same_total
      FROM public.salary_worked_days
     WHERE employee_id = v_employee_id
       AND work_date   = v_date
       AND id <> NEW.id;

  ELSIF TG_TABLE_NAME = 'salary_absence_days' THEN
    v_employee_id := NEW.employee_id;
    v_date        := NEW.absence_date;

    SELECT COALESCE(SUM(hours), 0) INTO v_other_total
      FROM public.salary_worked_days
     WHERE employee_id = v_employee_id
       AND work_date   = v_date;

    SELECT COALESCE(SUM(hours), 0) INTO v_same_total
      FROM public.salary_absence_days
     WHERE employee_id = v_employee_id
       AND absence_date = v_date
       AND id <> NEW.id;

  ELSE
    -- Defensive: should not be reachable given the trigger bindings below.
    RETURN NEW;
  END IF;

  v_total := v_other_total + v_same_total + NEW.hours;

  IF v_total > 24 THEN
    RAISE EXCEPTION 'Total tid (arbete + frånvaro) för % får inte överstiga 24 timmar (försökte boka %, befintligt %)',
      v_date, NEW.hours, (v_other_total + v_same_total)
      USING ERRCODE = 'check_violation';
  END IF;

  RETURN NEW;
END;
$$;
