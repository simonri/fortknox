CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.cash_accounts FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_cash_accounts_invoice_payee AFTER UPDATE ON public.cash_accounts FOR EACH ROW WHEN (((old.bank_name IS DISTINCT FROM new.bank_name) OR (old.clearing_number IS DISTINCT FROM new.clearing_number) OR (old.account_number IS DISTINCT FROM new.account_number) OR (old.bankgiro IS DISTINCT FROM new.bankgiro) OR (old.plusgiro IS DISTINCT FROM new.plusgiro) OR (old.swish IS DISTINCT FROM new.swish) OR (old.payee_iban IS DISTINCT FROM new.payee_iban) OR (old.bic IS DISTINCT FROM new.bic) OR (old.bank_code IS DISTINCT FROM new.bank_code) OR (old.foreign_account_number IS DISTINCT FROM new.foreign_account_number) OR (old.invoice_payee IS DISTINCT FROM new.invoice_payee))) EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER audit_cash_accounts_routing AFTER UPDATE ON public.cash_accounts FOR EACH ROW WHEN (((old.enabled IS DISTINCT FROM new.enabled) OR (old.is_primary IS DISTINCT FROM new.is_primary))) EXECUTE FUNCTION public.audit_cash_account_routing();

CREATE TRIGGER audit_cash_accounts_voucher_series AFTER UPDATE ON public.cash_accounts FOR EACH ROW WHEN ((old.voucher_series IS DISTINCT FROM new.voucher_series)) EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER bank_configuration_writer_guard BEFORE INSERT OR DELETE OR UPDATE ON public.cash_accounts FOR EACH ROW EXECUTE FUNCTION public.guard_bank_configuration_writer();

CREATE TRIGGER cash_accounts_identity_carries_payee_iban BEFORE UPDATE OF iban ON public.cash_accounts FOR EACH ROW EXECUTE FUNCTION public.cash_accounts_payee_iban_follows_identity();

CREATE TRIGGER cash_accounts_payee_admin_only BEFORE INSERT OR UPDATE ON public.cash_accounts FOR EACH ROW EXECUTE FUNCTION public.cash_accounts_payee_admin_only();

CREATE TRIGGER cash_accounts_updated_at BEFORE UPDATE ON public.cash_accounts FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER mirror_invoice_payee_defaults_on_cash_account AFTER UPDATE ON public.cash_accounts FOR EACH ROW WHEN (((old.bank_name IS DISTINCT FROM new.bank_name) OR (old.clearing_number IS DISTINCT FROM new.clearing_number) OR (old.account_number IS DISTINCT FROM new.account_number) OR (old.bankgiro IS DISTINCT FROM new.bankgiro) OR (old.plusgiro IS DISTINCT FROM new.plusgiro) OR (old.swish IS DISTINCT FROM new.swish) OR (old.payee_iban IS DISTINCT FROM new.payee_iban) OR (old.bic IS DISTINCT FROM new.bic) OR (old.bank_code IS DISTINCT FROM new.bank_code) OR (old.foreign_account_number IS DISTINCT FROM new.foreign_account_number) OR (old.invoice_payee IS DISTINCT FROM new.invoice_payee))) EXECUTE FUNCTION public.trg_mirror_invoice_payee_defaults();
