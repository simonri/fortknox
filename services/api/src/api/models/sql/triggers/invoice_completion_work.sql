CREATE TRIGGER invoice_completion_work_audit AFTER INSERT OR DELETE OR UPDATE ON public.invoice_completion_work FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER invoice_completion_work_updated BEFORE UPDATE ON public.invoice_completion_work FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
