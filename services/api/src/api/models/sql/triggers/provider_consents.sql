CREATE TRIGGER update_provider_consents_updated_at BEFORE UPDATE ON public.provider_consents FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
