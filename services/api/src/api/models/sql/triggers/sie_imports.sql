CREATE TRIGGER audit_sie_imports_insert AFTER INSERT OR DELETE ON public.sie_imports FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER audit_sie_imports_update AFTER UPDATE ON public.sie_imports FOR EACH ROW WHEN (((old.job_state IS NULL) OR (new.job_state IS NULL) OR (old.job_state IS DISTINCT FROM new.job_state) OR (old.status IS DISTINCT FROM new.status) OR (old.error_message IS DISTINCT FROM new.error_message) OR (old.audit_mode IS DISTINCT FROM new.audit_mode) OR ((old.manifest -> 'input'::text) IS DISTINCT FROM (new.manifest -> 'input'::text)))) EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER guard_sie_execution_metadata BEFORE INSERT OR DELETE OR UPDATE ON public.sie_imports FOR EACH ROW EXECUTE FUNCTION public.guard_sie_execution_metadata();

CREATE TRIGGER handoff_sie_replacement AFTER UPDATE OF job_state ON public.sie_imports FOR EACH ROW EXECUTE FUNCTION public.handoff_sie_replacement();

CREATE TRIGGER project_sie_operation AFTER INSERT OR UPDATE OF job_state, chunks_done, job_result, error_message ON public.sie_imports FOR EACH ROW EXECUTE FUNCTION public.project_sie_operation();

CREATE TRIGGER sie_imports_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.sie_imports FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER sie_imports_updated_at BEFORE UPDATE ON public.sie_imports FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER stamp_sie_undone_at BEFORE INSERT OR UPDATE ON public.sie_imports FOR EACH ROW EXECUTE FUNCTION public.stamp_sie_undone_at();

CREATE TRIGGER zz_sie_next_period_review BEFORE UPDATE OF job_state ON public.sie_imports FOR EACH ROW EXECUTE FUNCTION public.flag_sie_next_period_review();
