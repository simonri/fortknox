CREATE FUNCTION public.salary_run_paid_by_bank() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
      FROM public.salary_run_payable_amounts(NEW.company_id, NEW.salary_run_id) pa
     WHERE pa.payable > 0
       AND NOT EXISTS (
         SELECT 1 FROM public.payment_orders po
          WHERE po.company_id = NEW.company_id
            AND po.salary_run_id = NEW.salary_run_id
            AND po.employee_id = pa.employee_id
            AND po.purpose = 'salary'
            AND po.status = 'executed')
  ) THEN
    UPDATE public.salary_runs
       SET status = 'paid', paid_at = now()
     WHERE id = NEW.salary_run_id
       AND company_id = NEW.company_id
       AND status = 'approved';
  END IF;
  RETURN NULL;
END;
$$;
