CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.dividend_distributions FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_dividend_distributions AFTER INSERT OR DELETE OR UPDATE ON public.dividend_distributions FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER dividend_distributions_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.dividend_distributions FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER dividend_distributions_guard BEFORE INSERT OR DELETE OR UPDATE ON public.dividend_distributions FOR EACH ROW EXECUTE FUNCTION public.dividend_distributions_guard();
