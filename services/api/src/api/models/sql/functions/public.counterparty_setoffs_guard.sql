CREATE FUNCTION public.counterparty_setoffs_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
     AND current_user = (SELECT pg_catalog.pg_get_userbyid(p.proowner) FROM pg_catalog.pg_proc p
          WHERE p.oid = 'public.cleanup_sandbox_user(uuid)'::pg_catalog.regprocedure)
     AND (SELECT pg_catalog.bool_and(cs.is_sandbox IS TRUE) FROM public.company_settings cs
          WHERE cs.company_id = OLD.company_id) IS TRUE THEN
    IF TG_OP = 'DELETE' THEN
      RETURN OLD;
    END IF;
    RETURN NEW;
  END IF;
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'SETOFF_DELETE_BLOCKED: a set-off is undone by a storno of its voucher, never deleted'
      USING ERRCODE = 'restrict_violation';
  END IF;
  IF OLD.status = 'booked' AND NEW.status = 'reversed'
     AND NEW.id = OLD.id
     AND NEW.company_id = OLD.company_id
     AND NEW.user_id = OLD.user_id
     AND NEW.party_id = OLD.party_id
     AND NEW.invoice_id = OLD.invoice_id
     AND NEW.supplier_invoice_id = OLD.supplier_invoice_id
     AND NEW.amount = OLD.amount
     AND NEW.currency = OLD.currency
     AND NEW.setoff_date = OLD.setoff_date
     AND NEW.journal_entry_id = OLD.journal_entry_id
     AND NEW.invoice_payment_id = OLD.invoice_payment_id
     AND NEW.supplier_invoice_payment_id = OLD.supplier_invoice_payment_id
     AND NEW.note IS NOT DISTINCT FROM OLD.note
     AND NEW.created_at = OLD.created_at THEN
    RETURN NEW;
  END IF;
  RAISE EXCEPTION 'SETOFF_IMMUTABLE: a set-off changes only from booked to reversed, by a storno of its voucher'
    USING ERRCODE = 'restrict_violation';
END;
$$;
