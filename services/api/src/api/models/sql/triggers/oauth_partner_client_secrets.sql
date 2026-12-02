CREATE TRIGGER oauth_partner_client_secrets_guard BEFORE DELETE OR UPDATE ON public.oauth_partner_client_secrets FOR EACH ROW EXECUTE FUNCTION public.oauth_partner_client_secrets_guard();
