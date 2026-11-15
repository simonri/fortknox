CREATE TRIGGER oauth_client_registrations_set_updated_at BEFORE UPDATE ON public.oauth_client_registrations FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
