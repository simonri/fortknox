CREATE TRIGGER audit_extension_data AFTER INSERT OR DELETE OR UPDATE ON public.extension_data FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER extension_data_block_migration_reset_source_authority_state BEFORE INSERT OR DELETE OR UPDATE ON public.extension_data FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_vat_state_mutation();

CREATE TRIGGER set_updated_at_extension_data BEFORE UPDATE ON public.extension_data FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
