CREATE FUNCTION public.enforce_contract_revenue_account() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM public.chart_of_accounts c
    WHERE c.company_id = NEW.company_id
      AND c.account_number = NEW.revenue_account
      AND c.default_vat_treatment IS NULL
      AND c.vat_box IS NULL
      AND c.default_vat_rate = 0
  ) THEN
    RAISE EXCEPTION 'Konto % ska finnas i kontoplanen utan momskod och momsruta och med momssats 0 för att ta upparbetade intäkter', NEW.revenue_account
      USING ERRCODE = 'check_violation';
  END IF;
  -- Only a newly named account: an upsert fires the INSERT trigger on its
  -- proposed row even when it updates, so a re-save of the account the
  -- settings already name (a method change) is not a new choice.
  IF (
       (TG_OP = 'INSERT' AND NOT EXISTS (
          SELECT 1 FROM public.contract_revenue_settings s
          WHERE s.company_id = NEW.company_id
            AND s.revenue_account = NEW.revenue_account))
       OR (TG_OP = 'UPDATE' AND NEW.revenue_account IS DISTINCT FROM OLD.revenue_account)
     )
     AND public.contract_revenue_account_in_use(NEW.company_id, NEW.revenue_account) THEN
    RAISE EXCEPTION 'CONTRACT_REVENUE_ACCOUNT_IN_USE' USING ERRCODE = 'PT409',
      HINT = 'The account carries posted lines outside the pågående-arbeten register; choose an account used only for it.';
  END IF;
  RETURN NEW;
END;
$$;
