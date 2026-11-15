CREATE TRIGGER audit_bank_file_imports AFTER INSERT OR DELETE OR UPDATE ON public.bank_file_imports FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER bank_file_imports_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.bank_file_imports FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER bank_file_imports_updated_at BEFORE UPDATE ON public.bank_file_imports FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
