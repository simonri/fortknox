CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.salary_run_employees FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER salary_run_employees_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.salary_run_employees FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER sre_updated_at BEFORE UPDATE ON public.salary_run_employees FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
