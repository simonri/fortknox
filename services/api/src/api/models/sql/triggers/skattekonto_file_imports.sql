CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.skattekonto_file_imports FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER skattekonto_file_imports_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.skattekonto_file_imports FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER update_skattekonto_file_imports_updated_at BEFORE UPDATE ON public.skattekonto_file_imports FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
