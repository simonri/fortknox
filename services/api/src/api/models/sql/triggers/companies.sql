CREATE TRIGGER audit_development_expenditure_model AFTER UPDATE OF development_expenditure_model ON public.companies FOR EACH ROW WHEN ((old.development_expenditure_model IS DISTINCT FROM new.development_expenditure_model)) EXECUTE FUNCTION public.audit_development_expenditure_model();

CREATE TRIGGER companies_auto_provision_inbox AFTER INSERT ON public.companies FOR EACH ROW EXECUTE FUNCTION public.auto_provision_company_inbox();

CREATE TRIGGER companies_byra_client_number_follows_team BEFORE UPDATE OF team_id ON public.companies FOR EACH ROW WHEN ((old.team_id IS DISTINCT FROM new.team_id)) EXECUTE FUNCTION public.companies_byra_client_number_follows_team();

CREATE TRIGGER companies_protect_migration_reset_source_archive BEFORE UPDATE OF archived_at, archived_by ON public.companies FOR EACH ROW EXECUTE FUNCTION public.protect_migration_reset_source_archive();

CREATE TRIGGER companies_updated_at BEFORE UPDATE ON public.companies FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER enforce_company_owner_only_columns BEFORE UPDATE ON public.companies FOR EACH ROW EXECUTE FUNCTION public.enforce_company_owner_only_columns();

CREATE TRIGGER ledger_days_company_insert AFTER INSERT ON public.companies FOR EACH ROW EXECUTE FUNCTION public.ledger_days_on_company_insert();

CREATE TRIGGER sync_fiscal_period_frameworks_on_form_change AFTER UPDATE OF entity_type ON public.companies FOR EACH ROW WHEN ((old.entity_type IS DISTINCT FROM new.entity_type)) EXECUTE FUNCTION public.sync_fiscal_period_frameworks_on_form_change();

CREATE TRIGGER trg_seed_trial_capability_grants AFTER INSERT ON public.companies FOR EACH ROW EXECUTE FUNCTION public.seed_trial_capability_grants();

CREATE TRIGGER zz_companies_block_migration_reset_source_mutation BEFORE UPDATE ON public.companies FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_company_mutation();
