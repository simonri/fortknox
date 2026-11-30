CREATE FUNCTION public.pos_sales_days_freeze_booked() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $$
BEGIN
  IF OLD.journal_entry_id IS NULL THEN
    RETURN NEW;
  END IF;
  IF NEW.day IS DISTINCT FROM OLD.day
     OR NEW.raw_body IS DISTINCT FROM OLD.raw_body
     OR NEW.raw_sha256 IS DISTINCT FROM OLD.raw_sha256
     OR NEW.gross IS DISTINCT FROM OLD.gross
     OR NEW.net IS DISTINCT FROM OLD.net
     OR NEW.vat IS DISTINCT FROM OLD.vat
     OR NEW.tips IS DISTINCT FROM OLD.tips
     OR NEW.tenders IS DISTINCT FROM OLD.tenders
     OR NEW.vat_groups IS DISTINCT FROM OLD.vat_groups
     OR NEW.business_date IS DISTINCT FROM OLD.business_date
     OR NEW.connection_id IS DISTINCT FROM OLD.connection_id
     OR NEW.company_id IS DISTINCT FROM OLD.company_id THEN
    RAISE EXCEPTION 'pos_sales_days % is booked: its day and archived answer cannot change', OLD.id
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.journal_entry_id IS DISTINCT FROM OLD.journal_entry_id AND NEW.journal_entry_id IS NOT NULL THEN
    RAISE EXCEPTION 'pos_sales_days % is already linked to a verifikat', OLD.id
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.journal_entry_id IS NULL AND EXISTS (
    SELECT 1 FROM public.journal_entries je
    WHERE je.id = OLD.journal_entry_id AND je.status IN ('posted', 'reversed')
  ) THEN
    RAISE EXCEPTION 'pos_sales_days % points at a posted verifikat: correct it with storno, never by unlinking', OLD.id
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
