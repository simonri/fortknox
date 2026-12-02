CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.skattekonto_transactions FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_skattekonto_transactions_link AFTER UPDATE ON public.skattekonto_transactions FOR EACH ROW WHEN (((old.journal_entry_id IS DISTINCT FROM new.journal_entry_id) OR (old.is_ignored IS DISTINCT FROM new.is_ignored))) EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER update_skattekonto_transactions_updated_at BEFORE UPDATE ON public.skattekonto_transactions FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
