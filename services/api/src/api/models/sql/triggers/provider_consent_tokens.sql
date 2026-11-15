CREATE TRIGGER invoice_completion_credentials_recovered AFTER UPDATE ON public.provider_consent_tokens FOR EACH ROW EXECUTE FUNCTION public.resume_invoice_completion_credentials();

CREATE TRIGGER provider_credentials_revision BEFORE UPDATE ON public.provider_consent_tokens FOR EACH ROW EXECUTE FUNCTION public.revise_provider_credentials();

CREATE TRIGGER update_provider_consent_tokens_updated_at BEFORE UPDATE ON public.provider_consent_tokens FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
