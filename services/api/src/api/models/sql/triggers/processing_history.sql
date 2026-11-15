CREATE TRIGGER processing_history_no_delete BEFORE DELETE ON public.processing_history FOR EACH ROW EXECUTE FUNCTION public.audit_log_immutable();

CREATE TRIGGER processing_history_no_update BEFORE UPDATE ON public.processing_history FOR EACH ROW EXECUTE FUNCTION public.audit_log_immutable();
