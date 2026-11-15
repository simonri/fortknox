CREATE TRIGGER set_peppol_access_updated_at BEFORE UPDATE ON public.peppol_access FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
