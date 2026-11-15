CREATE TRIGGER mail_connections_updated_at BEFORE UPDATE ON public.mail_connections FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
