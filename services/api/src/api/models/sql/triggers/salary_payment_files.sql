CREATE TRIGGER enforce_salary_payment_file_version BEFORE INSERT ON public.salary_payment_files FOR EACH ROW EXECUTE FUNCTION public.enforce_salary_payment_file_version();

CREATE TRIGGER enforce_salary_payment_files_worm BEFORE INSERT OR DELETE OR UPDATE ON public.salary_payment_files FOR EACH ROW EXECUTE FUNCTION public.enforce_salary_payment_files_worm();

CREATE TRIGGER refuse_salary_payment_file_in_bank_payment BEFORE INSERT ON public.salary_payment_files FOR EACH ROW EXECUTE FUNCTION public.refuse_salary_payment_file_in_bank_payment();

CREATE TRIGGER salary_payment_files_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.salary_payment_files FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();
