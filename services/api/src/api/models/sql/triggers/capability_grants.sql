CREATE TRIGGER set_updated_at_capability_grants BEFORE UPDATE ON public.capability_grants FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
