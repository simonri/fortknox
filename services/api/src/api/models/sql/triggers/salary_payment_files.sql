CREATE TRIGGER enforce_salary_payment_files_worm BEFORE INSERT OR DELETE OR UPDATE ON public.salary_payment_files FOR EACH ROW EXECUTE FUNCTION public.enforce_salary_payment_files_worm();

CREATE TRIGGER salary_payment_files_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.salary_payment_files FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();
