CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.accrual_schedules FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_accrual_schedules AFTER INSERT OR DELETE OR UPDATE ON public.accrual_schedules FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER enforce_accrual_schedule_delete_guard BEFORE DELETE ON public.accrual_schedules FOR EACH ROW EXECUTE FUNCTION public.enforce_accrual_schedule_delete_guard();

CREATE TRIGGER set_updated_at_accrual_schedules BEFORE UPDATE ON public.accrual_schedules FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
