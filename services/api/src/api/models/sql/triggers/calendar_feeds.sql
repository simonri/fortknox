CREATE TRIGGER calendar_feeds_updated_at BEFORE UPDATE ON public.calendar_feeds FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
