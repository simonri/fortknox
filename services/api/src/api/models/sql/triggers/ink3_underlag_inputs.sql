CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.ink3_underlag_inputs FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_ink3_underlag_inputs AFTER INSERT OR DELETE OR UPDATE ON public.ink3_underlag_inputs FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER ink3_underlag_inputs_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.ink3_underlag_inputs FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER set_updated_at_ink3_underlag_inputs BEFORE UPDATE ON public.ink3_underlag_inputs FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
