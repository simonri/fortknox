CREATE FUNCTION public.salary_runs_payslip_sections_write_once() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF OLD.payslip_sections_issued_at IS NOT NULL AND (
       NEW.payslip_sections_issued_at IS DISTINCT FROM OLD.payslip_sections_issued_at
    OR NEW.payslip_show_employer_cost IS DISTINCT FROM OLD.payslip_show_employer_cost
    OR NEW.payslip_show_breakdown IS DISTINCT FROM OLD.payslip_show_breakdown
  ) THEN
    RAISE EXCEPTION 'The payslip sections of salary run % were fixed when its payslips were issued and cannot change', OLD.id
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
