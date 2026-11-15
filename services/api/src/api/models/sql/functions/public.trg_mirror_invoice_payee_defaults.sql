CREATE FUNCTION public.trg_mirror_invoice_payee_defaults() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
  -- An account revoked as payee stops being a default (the defaults DELETE
  -- trigger then drops that currency from the map). invoice_payee is
  -- admin-only (cash_accounts_payee_admin_only), so this cannot be reached
  -- by a member; enabled is member-level and deliberately does not revoke.
  -- The field read sits in its own branch: plpgsql resolves NEW.<field> per
  -- expression, and this function also fires for invoice_payee_defaults
  -- rows, which have no invoice_payee column.
  IF TG_TABLE_NAME = 'cash_accounts' THEN
    IF TG_OP = 'UPDATE' AND NEW.invoice_payee = false AND OLD.invoice_payee = true THEN
      DELETE FROM public.invoice_payee_defaults WHERE cash_account_id = NEW.id;
    END IF;
  END IF;
  IF TG_TABLE_NAME = 'invoice_payee_defaults' THEN
    IF TG_OP = 'DELETE' THEN
      PERFORM public.mirror_invoice_payee_defaults(OLD.company_id, OLD.currency);
    ELSIF TG_OP = 'UPDATE' AND OLD.currency IS DISTINCT FROM NEW.currency THEN
      PERFORM public.mirror_invoice_payee_defaults(NEW.company_id, OLD.currency);
    ELSE
      PERFORM public.mirror_invoice_payee_defaults(NEW.company_id);
    END IF;
  ELSE
    PERFORM public.mirror_invoice_payee_defaults(NEW.company_id);
  END IF;
  RETURN NULL;
END;
$$;
