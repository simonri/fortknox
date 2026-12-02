CREATE FUNCTION public.refuse_salary_payment_file_in_bank_payment() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM public.payment_orders po
     WHERE po.company_id = NEW.company_id
       AND po.salary_run_id = NEW.salary_run_id
       AND po.purpose = 'salary'
       AND po.status IN ('draft', 'approved', 'submitted', 'awaiting_signature',
                         'awaiting_second_signer', 'accepted', 'executed')) THEN
    RAISE EXCEPTION 'salary run % is paid through the bank: a payment file would pay it a second time', NEW.salary_run_id
      USING ERRCODE = 'check_violation',
            HINT = 'salary_run_in_bank_payment';
  END IF;
  RETURN NEW;
END;
$$;
