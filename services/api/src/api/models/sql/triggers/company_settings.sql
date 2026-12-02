CREATE TRIGGER audit_company_settings AFTER INSERT OR DELETE OR UPDATE ON public.company_settings FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER company_settings_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.company_settings FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER company_settings_guard_reminders_automatic BEFORE INSERT OR UPDATE OF send_invoice_reminders, reminders_automatic_at, reminders_automatic_by ON public.company_settings FOR EACH ROW EXECUTE FUNCTION public.guard_reminders_automatic();

CREATE TRIGGER company_settings_sandbox_immutable BEFORE INSERT OR UPDATE ON public.company_settings FOR EACH ROW EXECUTE FUNCTION public.enforce_company_settings_sandbox_immutable();

CREATE TRIGGER company_settings_stamp_reminders_enabled_at BEFORE INSERT OR UPDATE OF send_invoice_reminders, reminders_enabled_at ON public.company_settings FOR EACH ROW EXECUTE FUNCTION public.stamp_reminders_enabled_at();

CREATE TRIGGER company_settings_sync_company_name AFTER INSERT OR UPDATE OF company_name ON public.company_settings FOR EACH ROW EXECUTE FUNCTION public.sync_company_name_from_settings();

CREATE TRIGGER company_settings_updated_at BEFORE UPDATE ON public.company_settings FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER enforce_invoice_email_recipient_settings_admin BEFORE INSERT OR UPDATE OF invoice_email_cc_addresses, invoice_email_bcc_addresses ON public.company_settings FOR EACH ROW EXECUTE FUNCTION public.enforce_invoice_email_recipient_settings_admin();

CREATE TRIGGER guard_sie_company_lock_date BEFORE UPDATE OF bookkeeping_locked_through ON public.company_settings FOR EACH ROW EXECUTE FUNCTION public.guard_sie_company_lock_date();
