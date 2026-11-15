CREATE TRIGGER audit_company_settings AFTER INSERT OR DELETE OR UPDATE ON public.company_settings FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER company_settings_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.company_settings FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER company_settings_sandbox_immutable BEFORE INSERT OR UPDATE ON public.company_settings FOR EACH ROW EXECUTE FUNCTION public.enforce_company_settings_sandbox_immutable();

CREATE TRIGGER company_settings_updated_at BEFORE UPDATE ON public.company_settings FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER enforce_invoice_email_recipient_settings_admin BEFORE INSERT OR UPDATE OF invoice_email_cc_addresses, invoice_email_bcc_addresses ON public.company_settings FOR EACH ROW EXECUTE FUNCTION public.enforce_invoice_email_recipient_settings_admin();

CREATE TRIGGER guard_sie_company_lock_date BEFORE UPDATE OF bookkeeping_locked_through ON public.company_settings FOR EACH ROW EXECUTE FUNCTION public.guard_sie_company_lock_date();
