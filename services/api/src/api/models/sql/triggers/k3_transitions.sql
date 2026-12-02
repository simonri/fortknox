CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.k3_transitions FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_k3_transitions AFTER INSERT OR DELETE OR UPDATE ON public.k3_transitions FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER guard_k3_transitions BEFORE INSERT OR DELETE OR UPDATE ON public.k3_transitions FOR EACH ROW EXECUTE FUNCTION public.guard_k3_transitions();

CREATE TRIGGER k3_transitions_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.k3_transitions FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER k3_transitions_updated_at BEFORE UPDATE ON public.k3_transitions FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
