CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.dividends FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_dividends AFTER INSERT OR DELETE OR UPDATE ON public.dividends FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER dividends_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.dividends FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER dividends_guard BEFORE DELETE OR UPDATE ON public.dividends FOR EACH ROW EXECUTE FUNCTION public.dividends_guard();

CREATE TRIGGER set_updated_at_dividends BEFORE UPDATE ON public.dividends FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
