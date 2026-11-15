CREATE TRIGGER set_updated_at_counterparty_directory BEFORE UPDATE ON public.counterparty_directory FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
