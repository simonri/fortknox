CREATE FUNCTION public.guard_self_billing_identity() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF NOT OLD.is_self_billed OR OLD.document_id IS NULL THEN
      RETURN OLD;
    END IF;
    -- The sandbox teardown: flag set, running as its owner, and the row's
    -- company still marked as a sandbox (as block_delete_collected_payment).
    IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
       AND current_user = (SELECT pg_catalog.pg_get_userbyid(p.proowner) FROM pg_catalog.pg_proc p
            WHERE p.oid = 'public.cleanup_sandbox_user(uuid)'::pg_catalog.regprocedure)
       AND (SELECT pg_catalog.bool_and(cs.is_sandbox IS TRUE) FROM public.company_settings cs
            WHERE cs.company_id = OLD.company_id) IS TRUE THEN
      RETURN OLD;
    END IF;
    RAISE EXCEPTION 'SI_SELF_BILL_IMMUTABLE: an issued self-billing invoice cannot be deleted; correct it with a credit note'
      USING ERRCODE = 'P0001';
  END IF;

  IF NOT OLD.is_self_billed AND NOT NEW.is_self_billed THEN
    RETURN NEW;
  END IF;
  IF NEW.is_self_billed IS DISTINCT FROM OLD.is_self_billed
     OR NEW.self_billing_number IS DISTINCT FROM OLD.self_billing_number
     OR NEW.supplier_invoice_number IS DISTINCT FROM OLD.supplier_invoice_number
     OR NEW.self_billing_agreement_ref IS DISTINCT FROM OLD.self_billing_agreement_ref
     OR NEW.self_billing_snapshot IS DISTINCT FROM OLD.self_billing_snapshot THEN
    RAISE EXCEPTION 'SI_SELF_BILL_IMMUTABLE: the number, agreement and parties of an issued self-billing invoice cannot change'
      USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END;
$$;
