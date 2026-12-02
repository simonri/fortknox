CREATE TRIGGER autogiro_settings_updated_at BEFORE UPDATE ON public.autogiro_settings FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
