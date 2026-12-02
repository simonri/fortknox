CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.beneficial_owner_assessments FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_beneficial_owner_assessments AFTER INSERT OR DELETE OR UPDATE ON public.beneficial_owner_assessments FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER beneficial_owner_assessments_append_only BEFORE DELETE OR UPDATE ON public.beneficial_owner_assessments FOR EACH ROW EXECUTE FUNCTION public.beneficial_owner_assessments_append_only();

CREATE TRIGGER beneficial_owner_assessments_block_migration_reset_source_mutat BEFORE INSERT OR DELETE OR UPDATE ON public.beneficial_owner_assessments FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();
