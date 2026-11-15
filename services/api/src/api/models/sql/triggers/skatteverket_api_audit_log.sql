CREATE TRIGGER skatteverket_api_audit_log_block_migration_reset_source_mutatio BEFORE INSERT OR DELETE OR UPDATE ON public.skatteverket_api_audit_log FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER skv_audit_no_delete BEFORE DELETE ON public.skatteverket_api_audit_log FOR EACH ROW EXECUTE FUNCTION public.skatteverket_audit_immutable();

CREATE TRIGGER skv_audit_no_update BEFORE UPDATE ON public.skatteverket_api_audit_log FOR EACH ROW EXECUTE FUNCTION public.skatteverket_audit_immutable();
