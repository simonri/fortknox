CREATE TRIGGER bokio_supplier_entries_audit AFTER INSERT OR DELETE OR UPDATE ON public.bokio_supplier_completion_entries FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER bokio_supplier_entries_updated BEFORE UPDATE ON public.bokio_supplier_completion_entries FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
