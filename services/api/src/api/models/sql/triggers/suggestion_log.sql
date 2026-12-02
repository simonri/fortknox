CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.suggestion_log FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER suggestion_log_append_only BEFORE DELETE OR UPDATE ON public.suggestion_log FOR EACH ROW EXECUTE FUNCTION public.suggestion_log_append_only();

CREATE TRIGGER suggestion_log_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.suggestion_log FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();
