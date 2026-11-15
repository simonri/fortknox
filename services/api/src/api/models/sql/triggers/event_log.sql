CREATE TRIGGER event_log_no_update BEFORE UPDATE ON public.event_log FOR EACH ROW EXECUTE FUNCTION public.audit_log_immutable();
