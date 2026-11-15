CREATE TRIGGER company_migration_resets_no_delete BEFORE DELETE ON public.company_migration_resets FOR EACH ROW EXECUTE FUNCTION public.company_migration_reset_audit_immutable();

CREATE TRIGGER company_migration_resets_no_truncate BEFORE TRUNCATE ON public.company_migration_resets FOR EACH STATEMENT EXECUTE FUNCTION public.company_migration_reset_audit_immutable();

CREATE TRIGGER company_migration_resets_no_update BEFORE UPDATE ON public.company_migration_resets FOR EACH ROW EXECUTE FUNCTION public.company_migration_reset_audit_immutable();
