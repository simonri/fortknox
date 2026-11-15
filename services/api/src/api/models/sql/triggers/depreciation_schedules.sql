CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.depreciation_schedules FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_depreciation_schedule_release AFTER UPDATE ON public.depreciation_schedules FOR EACH ROW WHEN (((old.journal_entry_id IS NOT NULL) AND (new.journal_entry_id IS NULL))) EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER block_posted_depreciation_schedule_delete BEFORE DELETE ON public.depreciation_schedules FOR EACH ROW EXECUTE FUNCTION public.block_posted_depreciation_schedule_delete();

CREATE TRIGGER depreciation_schedules_updated_at BEFORE UPDATE ON public.depreciation_schedules FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER enforce_depreciation_schedule_immutability BEFORE UPDATE ON public.depreciation_schedules FOR EACH ROW EXECUTE FUNCTION public.enforce_depreciation_schedule_immutability();
