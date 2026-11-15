CREATE TRIGGER bokio_supplier_work_audit AFTER INSERT OR DELETE OR UPDATE ON public.bokio_supplier_completion_work FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER bokio_supplier_work_updated BEFORE UPDATE ON public.bokio_supplier_completion_work FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
