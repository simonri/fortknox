CREATE TRIGGER set_peppol_registrations_updated_at BEFORE UPDATE ON public.peppol_registrations FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
