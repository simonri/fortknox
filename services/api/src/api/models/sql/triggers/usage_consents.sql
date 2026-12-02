CREATE TRIGGER usage_consents_updated_at BEFORE UPDATE ON public.usage_consents FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
