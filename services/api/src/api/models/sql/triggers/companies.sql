CREATE TRIGGER companies_auto_provision_inbox AFTER INSERT ON public.companies FOR EACH ROW EXECUTE FUNCTION public.auto_provision_company_inbox();

CREATE TRIGGER companies_protect_migration_reset_source_archive BEFORE UPDATE OF archived_at, archived_by ON public.companies FOR EACH ROW EXECUTE FUNCTION public.protect_migration_reset_source_archive();

CREATE TRIGGER companies_updated_at BEFORE UPDATE ON public.companies FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER enforce_company_owner_only_columns BEFORE UPDATE ON public.companies FOR EACH ROW EXECUTE FUNCTION public.enforce_company_owner_only_columns();

CREATE TRIGGER trg_seed_trial_capability_grants AFTER INSERT ON public.companies FOR EACH ROW EXECUTE FUNCTION public.seed_trial_capability_grants();

CREATE TRIGGER zz_companies_block_migration_reset_source_mutation BEFORE UPDATE ON public.companies FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_company_mutation();
