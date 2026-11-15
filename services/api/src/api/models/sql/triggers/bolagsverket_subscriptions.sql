CREATE TRIGGER set_updated_at_bolagsverket_subscriptions BEFORE UPDATE ON public.bolagsverket_subscriptions FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
