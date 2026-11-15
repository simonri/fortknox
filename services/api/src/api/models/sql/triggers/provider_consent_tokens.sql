CREATE TRIGGER update_provider_consent_tokens_updated_at BEFORE UPDATE ON public.provider_consent_tokens FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
