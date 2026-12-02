CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.ku31_filings FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_ku31_filings AFTER INSERT OR DELETE OR UPDATE ON public.ku31_filings FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER ku31_filings_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.ku31_filings FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER set_updated_at_ku31_filings BEFORE UPDATE ON public.ku31_filings FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
