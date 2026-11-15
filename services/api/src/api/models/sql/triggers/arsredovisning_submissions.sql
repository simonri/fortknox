CREATE TRIGGER arsredovisning_submissions_block_migration_reset_source_mutatio BEFORE INSERT OR DELETE OR UPDATE ON public.arsredovisning_submissions FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER audit_arsred_submissions AFTER INSERT OR DELETE OR UPDATE ON public.arsredovisning_submissions FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER enforce_arsred_submission_immutability BEFORE UPDATE ON public.arsredovisning_submissions FOR EACH ROW EXECUTE FUNCTION public.enforce_arsred_submission_immutability();

CREATE TRIGGER set_updated_at_arsred_submissions BEFORE UPDATE ON public.arsredovisning_submissions FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER validate_arsredovisning_submission_version_links BEFORE INSERT OR UPDATE ON public.arsredovisning_submissions FOR EACH ROW EXECUTE FUNCTION public.validate_annual_report_company_links();
