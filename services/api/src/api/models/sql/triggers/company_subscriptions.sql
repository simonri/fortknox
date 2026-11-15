CREATE TRIGGER set_updated_at_company_subscriptions BEFORE UPDATE ON public.company_subscriptions FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
