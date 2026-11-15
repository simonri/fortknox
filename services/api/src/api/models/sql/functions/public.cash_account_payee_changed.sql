CREATE FUNCTION public.cash_account_payee_changed(old_row public.cash_accounts, new_row public.cash_accounts) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO ''
    AS $$
  SELECT old_row.bank_name              IS DISTINCT FROM new_row.bank_name
      OR old_row.clearing_number        IS DISTINCT FROM new_row.clearing_number
      OR old_row.account_number         IS DISTINCT FROM new_row.account_number
      OR old_row.bankgiro               IS DISTINCT FROM new_row.bankgiro
      OR old_row.plusgiro               IS DISTINCT FROM new_row.plusgiro
      OR old_row.swish                  IS DISTINCT FROM new_row.swish
      OR old_row.payee_iban             IS DISTINCT FROM new_row.payee_iban
      OR old_row.bic                    IS DISTINCT FROM new_row.bic
      OR old_row.bank_code              IS DISTINCT FROM new_row.bank_code
      OR old_row.foreign_account_number IS DISTINCT FROM new_row.foreign_account_number
      OR old_row.invoice_payee          IS DISTINCT FROM new_row.invoice_payee
$$;
