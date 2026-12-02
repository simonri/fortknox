CREATE TRIGGER digital_mailbox_connections_updated_at BEFORE UPDATE ON public.digital_mailbox_connections FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
