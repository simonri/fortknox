CREATE TRIGGER sie_account_mappings_updated_at BEFORE UPDATE ON public.sie_account_mappings FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
