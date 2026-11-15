CREATE TRIGGER update_inbox_rate_counters_updated_at BEFORE UPDATE ON public.inbox_rate_counters FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
