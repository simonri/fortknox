CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.owner_loans FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_owner_loans AFTER INSERT OR DELETE OR UPDATE ON public.owner_loans FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER owner_loans_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.owner_loans FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER owner_loans_guard BEFORE DELETE OR UPDATE ON public.owner_loans FOR EACH ROW EXECUTE FUNCTION public.owner_loans_guard();

CREATE TRIGGER set_updated_at_owner_loans BEFORE UPDATE ON public.owner_loans FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
