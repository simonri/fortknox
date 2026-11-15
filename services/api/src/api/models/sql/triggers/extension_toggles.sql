CREATE TRIGGER extension_toggles_updated_at BEFORE UPDATE ON public.extension_toggles FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
