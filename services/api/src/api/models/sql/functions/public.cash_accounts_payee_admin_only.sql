CREATE FUNCTION public.cash_accounts_payee_admin_only() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $_$
DECLARE
  v_touches boolean;
BEGIN
  IF TG_OP = 'INSERT' THEN
    v_touches := NEW.invoice_payee
      OR COALESCE(NEW.bank_name, NEW.clearing_number, NEW.account_number, NEW.bankgiro,
                  NEW.plusgiro, NEW.swish, NEW.payee_iban, NEW.bic, NEW.bank_code,
                  NEW.foreign_account_number) IS NOT NULL;
  ELSE
    v_touches := public.cash_account_payee_changed(OLD, NEW);
  END IF;
  IF v_touches AND app.current_user_id() IS NOT NULL AND NOT public.user_is_company_admin(NEW.company_id) THEN
    RAISE EXCEPTION 'INVOICE_PAYEE_ADMIN_ONLY: only owner or admin may change where customer invoices are paid'
      USING ERRCODE = '42501';
  END IF;
  -- A customer pays to a giro or bank account (BAS 1920-1999). A PSP clearing
  -- row (1584, 1680, 1686) or a till (1910-1919) can never be printed as
  -- payee, whoever writes it: the routes check this too, this is the floor.
  IF NEW.invoice_payee AND NEW.ledger_account !~ '^19[2-9]\d$' THEN
    RAISE EXCEPTION 'INVOICE_PAYEE_ACCOUNT_INVALID: only a giro or bank account (BAS 1920-1999) can be printed as payee, not %', NEW.ledger_account
      USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END;
$_$;
