CREATE TRIGGER btu_updated_at BEFORE UPDATE ON public.booking_template_usage FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
