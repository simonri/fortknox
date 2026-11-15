CREATE TRIGGER set_updated_at_company_capability_config BEFORE UPDATE ON public.company_capability_config FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
