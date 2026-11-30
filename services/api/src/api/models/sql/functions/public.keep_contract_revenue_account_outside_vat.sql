CREATE FUNCTION public.keep_contract_revenue_account_outside_vat() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.default_vat_treatment IS NULL AND NEW.vat_box IS NULL AND NEW.default_vat_rate IS NOT DISTINCT FROM 0 THEN
    RETURN NEW;
  END IF;
  IF TG_OP = 'UPDATE'
     AND NEW.account_number IS NOT DISTINCT FROM OLD.account_number
     AND NEW.default_vat_treatment IS NOT DISTINCT FROM OLD.default_vat_treatment
     AND NEW.vat_box IS NOT DISTINCT FROM OLD.vat_box
     AND NEW.default_vat_rate IS NOT DISTINCT FROM OLD.default_vat_rate THEN
    RETURN NEW;
  END IF;
  IF EXISTS (
       SELECT 1 FROM public.contract_revenue_settings s
       WHERE s.company_id = NEW.company_id
         AND s.revenue_account = NEW.account_number
     )
     OR EXISTS (
       SELECT 1 FROM public.contract_revenue_bookings b
       WHERE b.company_id = NEW.company_id
         AND b.revenue_account = NEW.account_number
     ) THEN
    RAISE EXCEPTION 'Konto % tar upparbetade intäkter och står utanför momsdeklarationen: momskod och momsruta ska vara tomma och momssatsen 0', NEW.account_number
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
