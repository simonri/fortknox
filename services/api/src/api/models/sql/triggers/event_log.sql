CREATE TRIGGER event_log_append_only BEFORE UPDATE ON public.event_log FOR EACH ROW EXECUTE FUNCTION public.event_log_append_only();
