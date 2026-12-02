CREATE FUNCTION public.enforce_budget_identity_and_default() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'UPDATE'
     AND (NEW.company_id IS DISTINCT FROM OLD.company_id
          OR NEW.fiscal_period_id IS DISTINCT FROM OLD.fiscal_period_id) THEN
    RAISE EXCEPTION 'En budget kan inte flyttas till ett annat räkenskapsår eller företag. Skapa en ny budget för det året.'
      USING ERRCODE = 'check_violation';
  END IF;

  IF NEW.is_default AND (TG_OP = 'INSERT' OR NOT OLD.is_default) THEN
    UPDATE public.budgets
       SET is_default = false
     WHERE fiscal_period_id = NEW.fiscal_period_id
       AND id <> NEW.id
       AND is_default;
  END IF;

  RETURN NEW;
END;
$$;
